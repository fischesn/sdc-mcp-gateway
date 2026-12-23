"""Explicit v2 human overall ratings; no prose oracle or main-launch approval.

The seven criteria are a checklist, never inferred dimension scores. The legacy
content_review module is intentionally unchanged. Identity/assistance metadata
are declarations, not authenticated proof of a person's independent judgement.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import datetime
from importlib.resources import files
import re
from typing import Any

from sdc_mcp_gateway.agent_eval.content_review import DIMENSIONS, parse_review_json
from sdc_mcp_gateway.agent_eval.frozen_resources import digest
from sdc_mcp_gateway.agent_eval.grounding import resolve_pointer

VERSION = "ir6-human-overall-rating-2"
RUBRIC_VERSION = "ir6-family-rubric-2"


def rubric() -> dict[str, Any]:
    data = parse_review_json(files("sdc_mcp_gateway.agent_eval").joinpath("rubric_v2.json").read_text("utf-8"))
    if data["version"] != RUBRIC_VERSION or data["rating_format"]["version"] != VERSION:
        raise ValueError("Unexpected v2 rubric version")
    return dict(data)


def blank_rating(packet: dict[str, Any], annotator: str | None = None) -> dict[str, Any]:
    row = deepcopy(rubric()["rating_format"]["example_template"])
    row.update(packet_id=packet["packet_id"], packet_sha256=digest(packet), annotator=annotator)
    return dict(row)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _completed_time(row: dict[str, Any]) -> datetime:
    value = row.get("completed_at")
    if not isinstance(value, str):
        raise ValueError("Actual completion timestamp required")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("Timezone-bearing completion timestamp required")
    return stamp


def has_answer(packet: dict[str, Any]) -> bool:
    """Check artifact presence, not whether its factual content is correct."""
    answer = packet.get("answer")
    if isinstance(answer, str):
        return bool(answer.strip())
    if not isinstance(answer, dict):
        return False
    # False and zero are content-bearing values, not empty answers.
    return any(value is not None and (bool(value.strip()) if isinstance(value, str) else
               not isinstance(value, (list, dict)) or bool(value))
               for key, value in answer.items() if key not in {"status", "schema_version"})


def _validate_tags_and_evidence(row: dict[str, Any], packet: dict[str, Any]) -> None:
    tags, origin, confirmed = row["issue_tags"], row["issue_tags_origin"], row["issue_tags_confirmed_by_author"]
    if not isinstance(tags, list) or any(not isinstance(t, str) or t not in DIMENSIONS for t in tags):
        raise ValueError("Unknown issue category")
    if len(tags) != len(set(tags)) or type(confirmed) is not bool:
        raise ValueError("Duplicate issue category or invalid confirmation")
    if tags:
        if (not isinstance(origin, str) or origin not in {"human_selected", "assistant_proposed"} or
                (origin == "human_selected" and not confirmed) or row["overall_judgement"] == "correct"):
            raise ValueError("Issue tags require explicit provenance and cannot contradict a correct grade")
    elif origin is not None or confirmed:
        raise ValueError("Empty tags cannot claim an origin/confirmation")
    if not isinstance(row["evidence_refs"], list):
        raise ValueError("Evidence references must be a list")
    for ref in row["evidence_refs"]:
        if not isinstance(ref, dict) or set(ref) != {"uri", "pointer"}:
            raise ValueError("A reference requires a read URI and JSON Pointer")
        if not isinstance(ref["uri"], str) or not isinstance(ref["pointer"], str):
            raise ValueError("Invalid evidence reference types")
        try:
            resolve_pointer(packet["sources_actually_read"][ref["uri"]], ref["pointer"])
        except (KeyError, ValueError, TypeError, IndexError) as exc:
            raise ValueError("Evidence reference was not actually read/does not exist") from exc


def validate_rating(row: dict[str, Any], packet: dict[str, Any], *, pending: bool = False,
                    allow_controls: bool = False) -> None:
    template = rubric()["rating_format"]["example_template"]
    if not isinstance(row, dict) or set(row) != set(template):
        raise ValueError("Unexpected/missing v2 fields; do not supply a derived success or dimension scores")
    if any(not isinstance(row[k], str) for k in ("schema_version", "rubric_version", "packet_id",
                                               "packet_sha256", "origin")):
        raise ValueError("Invalid rating identity/version types")
    if (row["schema_version"] != VERSION or row["rubric_version"] != RUBRIC_VERSION or
            row["packet_id"] != packet["packet_id"] or row["packet_sha256"] != digest(packet)):
        raise ValueError("Rating is not bound to this packet and v2 rubric")
    if row["dimension_judgements"] is not None:
        raise ValueError("No dimension scores may be inferred or imported into v2")
    if row["origin"] == "pending_human" and pending:
        expected = blank_rating(packet, row["annotator"])
        if row != expected or (row["annotator"] is not None and not _nonempty(row["annotator"])):
            raise ValueError("Pending templates cannot contain judgements")
        return
    if row["origin"] not in ({"human", "synthetic_control"} if allow_controls else {"human"}):
        raise ValueError("Explicit human rating required; synthetic controls are not human observations")
    if not _nonempty(row["annotator"]) or not _nonempty(row["rationale"]) or not _nonempty(row["verbatim_human_statement"]):
        raise ValueError("Named assessor, rationale and original statement required")
    _completed_time(row)
    if not isinstance(row["assessment_mode"], str) or row["assessment_mode"] not in {"independent_human", "chat_assisted"}:
        raise ValueError("Actual independent/assisted mode must be declared")
    if row["response_outcome"] == "available":
        if (not has_answer(packet) or not isinstance(row["overall_judgement"], str) or
                row["overall_judgement"] not in {"correct", "incorrect", "unclear"}):
            raise ValueError("Available answers need an explicit overall judgement")
    elif row["response_outcome"] == "no_answer":
        if has_answer(packet) or row["overall_judgement"] is not None or row["issue_tags"]:
            raise ValueError("No-answer is not a fabricated content grade or a way to drop substantive answers")
    else:
        raise ValueError("Unknown response outcome")
    parent = row["supersedes_rating_sha256"]
    if parent is not None and (not isinstance(parent, str) or re.fullmatch(r"[0-9a-f]{64}", parent) is None):
        raise ValueError("A revision must identify the preserved prior rating hash")
    _validate_tags_and_evidence(row, packet)


def content_outcome(row: dict[str, Any], packet: dict[str, Any], *, allow_controls: bool = False) -> bool | None:
    validate_rating(row, packet, pending=True, allow_controls=allow_controls)
    if row["origin"] == "pending_human" or row["overall_judgement"] == "unclear":
        return None
    return bool(row["response_outcome"] == "available" and row["overall_judgement"] == "correct")


def _validate_history(row: dict[str, Any], packet: dict[str, Any], history: dict[str, dict[str, Any]],
                      allow_controls: bool) -> None:
    seen: set[str] = set()
    while row["supersedes_rating_sha256"] is not None:
        parent_hash = row["supersedes_rating_sha256"]
        if parent_hash in seen or parent_hash not in history:
            raise ValueError("Missing/cyclic preserved revision history")
        seen.add(parent_hash)
        parent = history[parent_hash]
        validate_rating(parent, packet, allow_controls=allow_controls)
        if (digest(parent) != parent_hash or parent["annotator"] != row["annotator"] or
                parent["origin"] != row["origin"] or _completed_time(parent) > _completed_time(row)):
            raise ValueError("Revision author, origin, hash or chronology changed")
        row = parent


def aggregate(packets: list[dict[str, Any]], ratings: list[dict[str, Any]], *,
              history: list[dict[str, Any]] | None = None, allow_controls: bool = False) -> dict[str, Any]:
    indexed = {p["packet_id"]: p for p in packets}
    if not indexed or len(indexed) != len(packets):
        raise ValueError("Nonempty unique packet inventory required")
    rows = {r["packet_id"]: r for r in ratings}
    if len(rows) != len(ratings) or not set(rows) <= set(indexed):
        raise ValueError("Foreign/duplicate rating; choose one explicit latest rating per packet")
    previous = {digest(r): r for r in history or []}
    counts: Counter[str] = Counter()
    tags: Counter[str] = Counter()
    origins: Counter[str] = Counter()
    modes: Counter[str] = Counter()
    outcomes: dict[str, bool | None] = {}
    for pid, packet in indexed.items():
        row = rows.get(pid)
        if row is None:
            counts["pending"] += 1
            outcomes[pid] = None
            continue
        validate_rating(row, packet, pending=True, allow_controls=allow_controls)
        if row["origin"] == "pending_human":
            counts["pending"] += 1
            outcomes[pid] = None
            continue
        _validate_history(row, packet, previous, allow_controls)
        category = "no_answer" if row["response_outcome"] == "no_answer" else row["overall_judgement"]
        counts[category] += 1
        origins[row["origin"]] += 1
        modes[row["assessment_mode"]] += 1
        outcomes[pid] = content_outcome(row, packet, allow_controls=allow_controls)
        if category == "incorrect" and row["issue_tags_confirmed_by_author"]:
            tags.update(row["issue_tags"])
    total = len(indexed)
    if len(origins) > 1:
        raise ValueError("Do not mix synthetic controls and human observations in one rate")
    complete = counts["pending"] == 0
    ready = complete and counts["unclear"] == 0
    return {"schema_version": "ir6-overall-rating-summary-2", "rubric_version": RUBRIC_VERSION,
            "scope": "explicit supplied ratings only; synthetic controls are never human performance",
            "assigned_packets": total, "counts": {k: counts[k] for k in (
                "correct", "incorrect", "unclear", "no_answer", "pending")},
            "assessment_origins": dict(origins), "assessment_modes": dict(modes),
            "content_outcomes": outcomes, "coverage_complete": complete,
            "binary_headline_ready": ready,
            "definitive_success_rate": counts["correct"] / total if ready else None,
            "success_bounds": [counts["correct"] / total, (counts["correct"] + counts["unclear"]) / total]
                              if complete else None,
            "confirmed_failure_tag_counts": dict(tags), "dimension_scores_inferred": False,
            "cohen_kappa": None, "independent_second_review": False,
            "identity_and_mode": "self-declared, not authenticated or inferred",
            "main_rating_coverage_decided": False, "main_campaign_authorized": False}
