"""Explicit D_NL terminology knowledge, independent of SDC-MIE execution.

Rules concern only the declared software profiles. No thresholds, therapy or unit
conversion. Sources are the terminology references already documented in IR2.
The mapper/config/expected answers are never imported by the baseline.
"""
from __future__ import annotations

from typing import Any

MDC = "urn:oid:1.2.840.10004.1.1.1.0.0.1"
UCUM = "http://unitsofmeasure.org"

# code, quantity term, canonical source unit. Synonyms are grammar/domain rules,
# not values or device selections. Pulse rate is NOT a heart-rate synonym.
CONCEPTS = (
    ("147842", "heart rate", "/min"), ("150456", "oxygen saturation", "%"),
    ("151562", "respiratory rate", "/min"), ("150364", "body temperature", "Cel"),
    ("149530", "oximeter pulse rate", "/min"), ("150448", "relative perfusion", "%"),
    ("150033", "arterial systolic pressure", "mm[Hg]"),
    ("150034", "arterial diastolic pressure", "mm[Hg]"),
    ("150035", "arterial mean pressure", "mm[Hg]"),
    ("150087", "central venous mean pressure", "mm[Hg]"),
    ("150276", "cardiac output", "L/min"), ("150404", "stroke volume", "mL"),
    ("151586", "ventilation rate", "/min"), ("151792", "airway pressure", "cm[H2O]"),
    ("151868", "tidal volume", "mL"), ("151880", "minute volume", "L/min"),
    ("151708", "end tidal carbon dioxide pressure", "mm[Hg]"),
    ("151716", "inspired carbon dioxide pressure", "mm[Hg]"),
    ("150352", "arterial temperature", "Cel"), ("150356", "airway temperature", "Cel"),
    ("150368", "core temperature", "Cel"), ("150372", "oesophageal temperature", "Cel"),
    ("150388", "skin temperature", "Cel"), ("150392", "tympanic temperature", "Cel"),
)
ALIASES = {"cardiac rate": "heart rate", "ecg heart rate": "heart rate",
           "spo2": "oxygen saturation", "peripheral oxygen saturation": "oxygen saturation",
           "breathing rate": "respiratory rate"}


def quantity(term: str) -> tuple[str, str, str] | None:
    normalized = " ".join(term.casefold().split())
    normalized = ALIASES.get(normalized, normalized)
    return next((row for row in CONCEPTS if row[1] == normalized), None)


def concept(metric: dict[str, Any]) -> tuple[str, str, str] | None:
    if metric.get("coding_system") != MDC or metric.get("coding_system_version") not in {None, ""}:
        return None
    return next((row for row in CONCEPTS if row[0] == metric.get("code")), None)


def compatible_unit(metric: dict[str, Any], entry: tuple[str, str, str]) -> bool:
    return (metric.get("unit_coding_system") == UCUM
            and metric.get("unit_coding_system_version") in {None, ""}
            and metric.get("unit") == entry[2])
