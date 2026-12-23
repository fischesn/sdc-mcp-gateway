"""Outcome-independent slot planning; no concrete held-out answers or model IDs."""
from __future__ import annotations

from collections import Counter
import random
from typing import Any

from sdc_mcp_gateway.agent_eval.frozen_resources import digest

ROLES = ("strong_reference", "cost_optimized_distinct_family", "open_model_distinct_family")


def annotation_plan(seed: int = 20261116) -> dict[str, Any]:
    """Select 90/360 slots before outputs exist: 15 per model-role/arm cell.

    Every family has four or five selected responses and every phrasing has 30.
    Model-role names are planning slots, not selected or available real models.
    """
    rng = random.Random(seed)
    families = [f"F{i:02d}" for i in range(1, 21)]
    rng.shuffle(families)
    selected = []
    for cell, (role, arm) in enumerate((r, a) for r in ROLES for a in ("GENERIC", "FULL")):
        for j in range(15):
            selected.append({"family": families[(cell * 20 // 6 + j) % 20],
                             "phrasing": (j + cell) % 3 + 1, "model_role": role, "arm": arm})
    cells = Counter((s["model_role"], s["arm"]) for s in selected)
    variants = Counter(s["phrasing"] for s in selected)
    family_counts = Counter(s["family"] for s in selected)
    assert len({tuple(s.values()) for s in selected}) == 90
    assert set(cells.values()) == {15} and set(variants.values()) == {30}
    assert set(family_counts.values()) == {4, 5}
    return {"schema_version": "ir6-annotation-slots-1", "seed": seed,
            "status": "prospective_plan_not_campaign_freeze", "total_primary_slots": 360,
            "double_annotation_slots": 90, "annotators_per_selected_slot": 2,
            "concrete_models_selected": False, "selected_slots": selected,
            "selected_slots_sha256": digest(selected),
            "selection_unit": "family/phrasing/model-role/arm, not observed answer quality"}
