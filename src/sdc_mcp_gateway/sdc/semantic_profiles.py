from __future__ import annotations

from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

PM = "http://standards.ieee.org/downloads/11073/11073-10207-2017/participant"
XSI = "http://www.w3.org/2001/XMLSchema-instance"


def load_profile_mdib(path: Path) -> Any:
    """Load a declared fixture and restore explicitly specified alarm presence.

    The SDK initial-values hook resets alarms. Restoration uses the provider
    transaction API, not a modification to an observed consumer snapshot.
    """
    from sdc11073.definitions_sdc import SdcV1Definitions
    from sdc11073.mdib import ProviderMdib

    mdib = ProviderMdib.from_mdib_file(str(path), SdcV1Definitions)
    root = ET.fromstring(path.read_bytes())
    conditions = [
        s for s in root.iter(f"{{{PM}}}State")
        if s.get(f"{{{XSI}}}type") == "pm:AlertConditionState" and "Presence" in s.attrib
    ]
    if conditions:
        transaction: Any
        with mdib.alert_state_transaction(set_determination_time=False) as transaction:
            for declared in conditions:
                state: Any = transaction.get_state(declared.attrib["DescriptorHandle"])
                state.Presence = declared.attrib["Presence"] in {"true", "1"}
    return mdib
