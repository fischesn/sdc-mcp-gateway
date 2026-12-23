from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from sdc_mcp_gateway.mapping.mapper import SdcMieMapper
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.models import MappingDocument, UnitAlias
from sdc_mcp_gateway.sdc.extractor import MdibSnapshotExtractor

ROOT = Path("config/informatics-ir2")
MDC = "urn:oid:1.2.840.10004.1.1.1.0.0.1"
UCUM = "http://unitsofmeasure.org"


def document() -> MappingDocument:
    return load_mapping(ROOT / "mapping.json")


def project(**overrides: object):
    args = dict(metric_handle="m.0", metric_code="147842", value=72, unit="/min",
                timestamp="2026-11-16T00:00:00Z", coding_system=MDC,
                unit_coding_system=UCUM)
    args.update(overrides)
    return SdcMieMapper(document()).map_metric(**args)


@pytest.mark.parametrize(("changes", "state"), [
    ({}, "mapped"),
    ({"coding_system": "urn:vendor:example"}, "unmapped"),
    ({"coding_system": None}, "unmapped"),
    ({"coding_system_version": "unknown-version"}, "unmapped"),
    ({"metric_code": "vendor:unknown"}, "unmapped"),
    ({"metric_code": None}, "unmapped"),
    ({"unit": None}, "unsupported"),
    ({"unit_coding_system": None}, "unsupported"),
    ({"unit": "mm[Hg]"}, "conflicting"),
    ({"unit_coding_system": "urn:vendor:unit"}, "conflicting"),
    ({"unit_coding_system_version": "different"}, "conflicting"),
    ({"unsupported": True}, "unsupported"),
    ({"unsupported": True, "unit": None}, "unsupported"),
])
def test_qualified_status_rules(changes, state) -> None:
    result = project(**changes)
    assert result.mapping_state == state
    assert result.mapped == (state == "mapped")
    assert result.value == 72
    assert result.unit == changes.get("unit", "/min")
    assert result.code == changes.get("metric_code", "147842")
    if state != "mapped":
        assert result.semantic_name is None and result.mapping_basis is None


@pytest.mark.parametrize(("provider", "profile", "code", "namespace", "state"), [
    ("urn:uuid:ir2-monitor", "monitor", None, None, "mapped"),
    ("urn:uuid:other", "monitor", None, None, "unmapped"),
    ("urn:uuid:ir2-monitor", "other", None, None, "unmapped"),
    ("urn:uuid:ir2-monitor", "monitor", "unknown", MDC, "conflicting"),
    ("urn:uuid:ir2-monitor", "monitor", "147842", "urn:vendor", "conflicting"),
    ("urn:uuid:ir2-monitor", "monitor", "150456", MDC, "conflicting"),
])
def test_handles_require_provider_and_profile(provider, profile, code, namespace, state) -> None:
    result = project(metric_handle="bound.147842", provider_id=provider, profile_id=profile,
                     metric_code=code, coding_system=namespace)
    assert result.mapping_state == state
    if state == "mapped":
        assert result.mapping_basis == "scoped_handle"
        assert result.semantic_name == "heart_rate"


def test_same_raw_code_in_different_namespaces_is_not_ambiguous() -> None:
    data = document().model_dump(exclude={"source_sha256", "schema_id"})
    vendor = deepcopy(data["mappings"][0])
    vendor.update(coding_system="urn:vendor", semantic_name="vendor_rate", handle_bindings=[])
    data["mappings"].append(vendor)
    doc = MappingDocument.model_validate(data)
    mapper = SdcMieMapper(doc)
    for namespace, expected in [(MDC, "heart_rate"), ("urn:vendor", "vendor_rate")]:
        result = mapper.map_metric("x", "147842", 72, "/min", "now",
                                   coding_system=namespace, unit_coding_system=UCUM)
        assert result.semantic_name == expected
    with pytest.raises(ValueError, match="ambiguous"):
        doc.by_code()


def test_only_explicit_unit_aliases_are_accepted_without_conversion() -> None:
    doc = document()
    doc.mappings[0].unit_aliases = [UnitAlias(coding_system=UCUM, code="min-1")]
    result = SdcMieMapper(doc).map_metric(
        "x", "147842", 72, "min-1", "now", coding_system=MDC, unit_coding_system=UCUM,
    )
    assert result.mapped and result.unit == "min-1" and result.value == 72


@pytest.mark.parametrize("mutation", ["duplicate_coding", "duplicate_binding", "unscoped",
                                      "missing_namespace", "duplicate_alias"])
def test_qualified_document_rejects_ambiguity(mutation) -> None:
    data = document().model_dump(exclude={"source_sha256", "schema_id"})
    if mutation == "duplicate_coding":
        data["mappings"].append(deepcopy(data["mappings"][0]))
    elif mutation == "duplicate_binding":
        data["mappings"][1]["handle_bindings"] = data["mappings"][0]["handle_bindings"]
    elif mutation == "unscoped":
        data["mappings"][0]["handles"] = ["shared"]
    elif mutation == "missing_namespace":
        data["mappings"][0]["coding_system"] = None
    else:
        alias = {"coding_system": UCUM, "code": "min-1"}
        data["mappings"][0]["unit_aliases"] = [alias, alias]
    with pytest.raises(ValidationError):
        MappingDocument.model_validate(data)


def test_new_mapping_does_not_repeat_legacy_nomenclature_error() -> None:
    assert project(metric_code="150456", unit="%").semantic_name == "spo2"
    assert project(metric_code="147842").semantic_name == "heart_rate"
    assert project(metric_code="150452", unit="%").mapping_state == "unmapped"


@pytest.mark.parametrize("path", sorted((ROOT / "profiles").glob("*-?.xml")), ids=lambda p: p.stem)
def test_declared_profile_extracts_qualified_values_and_alarm_sources(path) -> None:
    from sdc_mcp_gateway.sdc.semantic_profiles import load_profile_mdib

    mdib = load_profile_mdib(path)
    snapshot = MdibSnapshotExtractor().extract(
        mdib, provider_epr="urn:uuid:ir2-test", profile_id=path.stem.rsplit("-", 1)[0],
    )
    mapped = SdcMieMapper(document()).map_device_metrics(snapshot)
    assert len(mapped) == 6 and all(m.mapped for m in mapped)
    assert all(m.coding_system == MDC and m.unit_coding_system == UCUM for m in mapped)
    assert len(snapshot.alarms) == 2
    condition = next(a for a in snapshot.alarms if a.handle == "ac0.mds0")
    assert condition.presence is True
    assert condition.source_metric_handles
    assert condition.source_metric_handles[0] in {m.handle for m in mapped}
    assert snapshot.provider_epr == "urn:uuid:ir2-test"


def test_extractor_never_substitutes_namespace_for_missing_code() -> None:
    from sdc_mcp_gateway.sdc.extractor import _extract_code

    class Coding:
        CodingSystem = MDC

    class Descriptor:
        Type = Coding()

    assert _extract_code(Descriptor()) is None


def test_negative_profile_retains_explicit_statuses() -> None:
    from sdc_mcp_gateway.sdc.semantic_profiles import load_profile_mdib

    snapshot = MdibSnapshotExtractor().extract(load_profile_mdib(ROOT / "profiles/negative.xml"))
    rows = SdcMieMapper(document()).map_device_metrics(snapshot)
    assert [m.mapping_state for m in sorted(rows, key=lambda m: m.handle)] == [
        "unmapped", "unmapped", "unmapped", "conflicting", "conflicting", "unsupported",
    ]
    assert all(not m.mapped and m.semantic_name is None for m in rows)


def test_legacy_missing_unit_is_not_imputed_and_unsupported_wins() -> None:
    mapper = SdcMieMapper(load_mapping("config/sdc_mie.yaml"))
    for unsupported in (False, True):
        result = mapper.map_metric("metric.hr", "147842", 72, None, "now",
                                   unsupported=unsupported)
        assert result.mapping_state == "unsupported" and result.unit is None

