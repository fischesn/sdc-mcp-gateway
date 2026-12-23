"""Installation and offline protocol checks; no device or API access."""
import json
from pathlib import Path
import runpy

import pytest

from sdc_mcp_gateway.sdc import family_testbed


def test_profile_matches_study_input():
    template = Path(family_testbed.__file__).parent / "fixtures/stream-monitor.xml"
    assert template.read_bytes() == Path("config/informatics-ir3/stream-monitor.xml").read_bytes()


def test_source_and_reception_are_distinct(monkeypatch):
    monkeypatch.syspath_prepend(str(Path("scripts/rr3a").resolve()))
    observe = runpy.run_path("scripts/rr3a/observe.py")["observe"]
    delayed = observe(1, 0, 2_000_000, 2_000_000)
    assert (delayed["source_ms"], delayed["receipt_ms"], delayed["metric"]) == (2000, 0, "stale")
    assert observe(1, 0, 0, 1_000_000)["metric"] == "fresh"


def test_history_fixture_has_discrete_transitions():
    events = runpy.run_path("scripts/rr5a/fixture.py")["events"]
    for shape in ("steady", "burst"):
        assert [(ms, d["presence"]) for _, ms, _, kind, _, d in events(10, shape, 1)
                if kind == "alert"] == [(20000, True), (40000, True), (80000, False)]


def test_two_device_protocol():
    protocol = runpy.run_path("scripts/rr3b_agent/protocol.py")
    select = protocol["selection"]
    reads = ["sdc://devices/monitor/history", "sdc://devices/ventilator/history"]
    assert select(json.dumps({"read": reads})) == reads
    for invalid in [reads * 2, ["sdc://devices/monitor/write"]]:
        with pytest.raises(ValueError):
            select(json.dumps({"read": invalid}))
    payload = protocol["request"]([], "answer")
    assert payload["model"] == "gpt-6.2-sol" and payload["reasoning"]["effort"] == "low"
    assert not payload["store"]
