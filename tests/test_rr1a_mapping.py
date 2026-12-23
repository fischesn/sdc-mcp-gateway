"""Independent decision cases for SDC-MIE 1.1 and the corrected demo inputs."""
from copy import deepcopy
import json
from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml

from sdc_mcp_gateway.mapping.mapper import SdcMieMapper
from sdc_mcp_gateway.mapping.mie_loader import MappingValidationError, load_mapping

TABLE = Path("config/informatics-ir2/mapping.json")
MDC = "urn:oid:1.2.840.10004.1.1.1.0.0.1"
UCUM = "http://unitsofmeasure.org"
HR, O2, PLETH = "147842", "150456", "150452"
DEMO = {"metric.hr": (HR, "beats/min"), "metric.spo2": (O2, "%")}


def rules():
    data = json.loads(TABLE.read_bytes())
    indexed = {r["code"]: r for r in data["mappings"]}
    data["mappings"] = [indexed[HR], indexed[O2]]
    indexed[HR]["unit_aliases"] = [{"code": "{beat}/min", "coding_system": UCUM}]
    return data


def load_pair(tmp_path, data, reverse):
    path = tmp_path / "pair.json"
    if reverse:
        data["mappings"].reverse()
    path.write_text(json.dumps(data), encoding="utf-8")
    return load_mapping(path)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("same_target", [False, True])
@pytest.mark.parametrize("key", ["code", "scope"])
def test_duplicate_keys_rejected_before_projection(tmp_path, key, same_target, reverse):
    data = rules()
    a, b = data["mappings"]
    if same_target:
        b.update(semantic_name=a["semantic_name"], unit=a["unit"])
    if key == "code":
        b["code"] = a["code"]
        error = "duplicate mapping codes"
    else:
        b["handle_bindings"] = deepcopy(a["handle_bindings"])
        error = "duplicate scoped handle"
    with pytest.raises(MappingValidationError, match=error):
        load_pair(tmp_path, data, reverse)


SCOPE = dict(provider_id="urn:uuid:ir2-monitor", profile_id="monitor")
MATCH = dict(metric_handle="bound.147842", **SCOPE)
ABSENT = dict(MATCH, metric_code=None, coding_system=None)
CASES = [
    ({}, "mapped", "qualified_code", "qualified identity"),
    (MATCH, "mapped", "qualified_code", "qualified identity"),
    (ABSENT, "mapped", "scoped_handle", "qualified identity"),
    (dict(ABSENT, provider_id="other"), "unmapped", None, "no qualified"),
    (dict(ABSENT, profile_id="other"), "unmapped", None, "no qualified"),
    (dict(ABSENT, metric_handle="other"), "unmapped", None, "no qualified"),
    (dict(MATCH, metric_code=O2, unit="%"), "conflicting", None, "contradicts"),
    (dict(MATCH, metric_code="unknown"), "conflicting", None, "contradicts"),
    (dict(MATCH, coding_system=None), "conflicting", None, "contradicts"),
    (dict(MATCH, coding_system_version="x"), "conflicting", None, "contradicts"),
    (dict(MATCH, coding_system="vendor", unit=None), "conflicting", None, "contradicts"),
    (dict(MATCH, metric_code=O2, unsupported=True), "unsupported", None, "extractor"),
    (dict(metric_code=None, unit=None), "unmapped", None, "no qualified"),
    (dict(metric_code=PLETH, unit="%"), "unmapped", None, "no qualified"),
    (dict(metric_code=O2), "conflicting", None, "source unit/"),
    (dict(unit="%"), "conflicting", None, "source unit/"),
    (dict(unit=None), "unsupported", None, "unit is missing"),
    (dict(unit_coding_system=None), "unsupported", None, "namespace is missing"),
    (dict(unit="{beat}/min"), "mapped", "qualified_code", "qualified identity"),
    (dict(unit="{beat}/min", unit_coding_system="vendor"), "conflicting", None, "source unit/"),
    (dict(unit="{beat}/min", unit_coding_system_version="x"), "conflicting", None, "source unit/"),
]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("changes,status,basis,reason", CASES)
def test_projection(tmp_path, reverse, changes, status, basis, reason):
    mapper = SdcMieMapper(load_pair(tmp_path, rules(), reverse))
    raw = dict(metric_handle="m", metric_code=HR, coding_system=MDC, unit="/min",
               unit_coding_system=UCUM, value=81, timestamp="2026-01-01T00:00:00Z",
               validity="Vld", freshness="stale")
    raw.update(changes)
    row = mapper.map_metric(**raw)
    assert (row.mapping_state, row.mapping_basis) == (status, basis)
    assert reason in row.mapping_reason
    assert row.mapped == (status == "mapped")
    assert row.semantic_name == ("heart_rate" if row.mapped else None)
    if not row.mapped:
        assert row.label is row.description is row.safety_class is None
    assert row.observed_unit == raw["unit"]
    for field, value in raw.items():
        if field != "unsupported":
            assert getattr(row, field.removeprefix("metric_")) == value


def test_examples_and_journal_are_distinct_but_agree_on_code_identity():
    demo = load_mapping("config/sdc_mie.yaml")
    journal = load_mapping(TABLE)
    assert (demo.version, journal.schema_version) == ("1.0.1", "1.1")
    for doc in (demo, journal):
        index = doc.by_code()
        assert index[HR].semantic_name == "heart_rate"
        assert index[O2].semantic_name == "spo2"
        assert PLETH not in index  # no scalar rule for the plethysmogram
    assert journal.by_code()[HR].unit == "/min"
    assert journal.by_code()[O2].unit == "%"
    for handle, pair in DEMO.items():
        rule = demo.by_handle()[handle]
        assert (rule.code, rule.unit) == pair


def test_demo_inputs_preserve_concept_unit_pairs():
    seen = set()

    def check(handle, code, unit):
        key = ".".join(handle.split(".")[:2])
        if key in DEMO:
            assert (code, unit) == DEMO[key]
            seen.add(key)

    for path in Path("config").glob("sim.*.yaml"):
        for device in yaml.safe_load(path.read_text(encoding="utf-8"))["devices"]:
            for m in device.get("metrics", []):
                check(m["handle"], m["code"], m["unit"])
    for path in Path("src/sdc_mcp_gateway/sdc/mdib_profiles").glob("*.xml"):
        for m in ElementTree.parse(path).iterfind(".//{*}Metric"):
            check(m.attrib["Handle"], m.find("{*}Type").get("Code"), m.find("{*}Unit").get("Code"))
    assert seen == set(DEMO)
