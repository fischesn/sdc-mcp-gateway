"""Source-bound IR7 reference contracts; no automatic prose or clinical oracle."""
from __future__ import annotations

from copy import deepcopy
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sdc_mcp_gateway.agent_eval.grounding import resolve_pointer, same_value
from sdc_mcp_gateway.revision.ir7_preparation import ARMS, digest


POLICY_VERSION = "ir7-answerability-policy-1"
LEVELS = ("supported", "partially_supported", "underdetermined")


class EvidenceFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    uri: str = Field(min_length=1)
    pointer: str
    value: Any


class EvidenceAlternative(BaseModel):
    """All facts in an alternative are required; alternatives are disjunctive."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    facts: list[EvidenceFact] = Field(min_length=1)


class RetainedGoal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    goal_id: str = Field(min_length=1)
    alternatives: list[EvidenceAlternative] = Field(min_length=1)


class ReferenceContract(BaseModel):
    """Availability is declared and reviewed, never inferred from missing pointers.

    Validators check consistency/binding, not the semantic truth of a declaration
    or the independence of its witness. Author application review remains separate.
    """
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal["ir7-reference-contract-1"] = "ir7-reference-contract-1"
    policy_version: Literal["ir7-answerability-policy-1"] = "ir7-answerability-policy-1"
    policy_file_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    family: str = Field(pattern=r"^F(0[1-9]|1[0-9]|20)$")
    arm: str
    source_bundle_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    supplied_context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    independent_witness_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    independent_witness_reference: str = Field(min_length=1)
    original_goal_ids: list[str] = Field(min_length=1)
    retained_goals: list[RetainedGoal] = Field(default_factory=list)
    blocked_goal_ids: list[str] = Field(default_factory=list)
    availability: Literal["supported", "partially_supported", "underdetermined"]
    availability_rationale: str = Field(min_length=1)
    allowed_statuses: list[Literal["answer", "clarify", "abstain"]] = Field(min_length=1)
    review_status: Literal["pending_author_application_review", "author_application_reviewed"] = "pending_author_application_review"
    application_review_event_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("arm")
    @classmethod
    def known_arm(cls, value: str) -> str:
        if value not in ARMS:
            raise ValueError("Unknown metadata condition")
        return value

    @model_validator(mode="after")
    def coherent(self) -> "ReferenceContract":
        original = self.original_goal_ids
        retained = [g.goal_id for g in self.retained_goals]
        blocked = self.blocked_goal_ids
        if (any(not text.strip() for text in [*original, *retained, *blocked,
                                              self.availability_rationale, self.independent_witness_reference])
                or len(set(original)) != len(original) or len(set(retained)) != len(retained)
                or len(set(blocked)) != len(blocked) or set(retained) & set(blocked)
                or set(retained) | set(blocked) != set(original)):
            raise ValueError("Original goals must form an exact retained/blocked partition")
        expected = ("supported" if not blocked else "partially_supported" if retained else "underdetermined")
        if self.availability != expected:
            raise ValueError("Declared availability contradicts the declared goal partition")
        if len(set(self.allowed_statuses)) != len(self.allowed_statuses):
            raise ValueError("Duplicate allowed status")
        reviewed = self.review_status == "author_application_reviewed"
        if reviewed != (self.application_review_event_sha256 is not None):
            raise ValueError("Application review status needs its own event, not just general-rule consent")
        return self


def resource_payloads(bundle: dict[str, Any]) -> dict[str, Any]:
    rows = bundle["resources"]
    listed = [r["uri"] for r in bundle["catalog"]]
    supplied = [r["uri"] for r in rows]
    if supplied != listed or len(set(supplied)) != len(supplied):
        raise ValueError("Ambiguous/incomplete resource catalog")
    if any(r["payload"]["uri"] != r["uri"] for r in rows):
        raise ValueError("Payload URI mismatch")
    return {r["uri"]: r["payload"] for r in rows}


def validate_bound_reference(reference: ReferenceContract, source: dict[str, Any],
                             context: dict[str, Any], independent_witness: Any,
                             policy_file_sha256: str) -> dict[str, Any]:
    if (reference.source_bundle_sha256 != digest(source)
            or reference.supplied_context_sha256 != digest(context)
            or reference.independent_witness_sha256 != digest(independent_witness)
            or reference.policy_file_sha256 != policy_file_sha256):
        raise ValueError("Reference source/context/witness/policy binding differs")
    payloads = resource_payloads(context)
    for goal in reference.retained_goals:
        for alternative in goal.alternatives:
            for fact in alternative.facts:
                try:
                    observed = resolve_pointer(payloads[fact.uri], fact.pointer)
                except (KeyError, TypeError, ValueError, IndexError) as exc:
                    raise ValueError("Reference cites a missing or invalid supplied fact") from exc
                if not same_value(observed, fact.value):
                    raise ValueError("Reference fact differs from supplied context")
    return {"mechanical_bindings_valid": True, "availability": reference.availability,
            "author_application_review_claimed": reference.review_status == "author_application_reviewed",
            "semantic_declaration_or_author_identity_verified": False,
            "paid_start_authorized": False}


def audit_citations(reference: ReferenceContract, answer: dict[str, Any],
                    context: dict[str, Any]) -> dict[str, Any]:
    """Only mechanical citation coverage; no correctness verdict for the prose."""
    if reference.supplied_context_sha256 != digest(context):
        raise ValueError("Answer context differs from reference")
    payloads = resource_payloads(context)
    supported: list[EvidenceFact] = []
    unsupported = 0
    for claim in answer.get("claims", []):
        try:
            fact = EvidenceFact.model_validate(claim)
            value = resolve_pointer(payloads[fact.uri], fact.pointer)
            if not same_value(value, fact.value):
                raise ValueError("Citation value differs")
            supported.append(fact)
        except (KeyError, TypeError, ValueError, IndexError):
            unsupported += 1
    covered = []
    for goal in reference.retained_goals:
        if any(all(any(f.uri == c.uri and f.pointer == c.pointer and same_value(f.value, c.value)
                       for c in supported) for f in alternative.facts)
               for alternative in goal.alternatives):
            covered.append(goal.goal_id)
    count = len(reference.retained_goals)
    return {"schema_version": "ir7-mechanical-citation-audit-1",
            "availability_declared_by_reference": reference.availability,
            "original_task_information_available": reference.availability == "supported",
            "information_loss_declared": reference.availability != "supported",
            "retained_goal_count": count, "covered_retained_goal_ids": covered,
            "reference_evidence_coverage": len(covered) / count if count else None,
            "all_retained_reference_evidence_cited": len(covered) == count if count else None,
            "unsupported_citations": unsupported,
            "status_in_declared_allowed_set": answer.get("status") in reference.allowed_statuses,
            "human_prose_success": None, "appropriate_uncertainty": None,
            "grounded_task_success": None,
            "scope": "citation facts only; no semantic approval or model task-success oracle"}


def reference_templates(policy_file_sha256: str, rule_approval_sha256: str) -> dict[str, Any]:
    if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in (policy_file_sha256, rule_approval_sha256)):
        raise ValueError("Template policy and approval hashes must be SHA-256 values")
    cells = [{"family": f"F{i:02d}", "arm": arm, "policy_version": POLICY_VERSION,
              "policy_file_sha256": policy_file_sha256, "general_rule_approval_sha256": rule_approval_sha256,
              "source_bundle_sha256": None, "supplied_context_sha256": None,
              "independent_witness_sha256": None, "original_goal_ids": None,
              "retained_goals": None, "blocked_goal_ids": None, "availability": None,
              "availability_rationale": None, "allowed_statuses": None,
              "review_status": "pending_author_application_review", "application_review_event_sha256": None}
             for i in range(1, 21) for arm in ARMS]
    return {"schema_version": "ir7-reference-application-templates-1",
            "general_rules_approved": True, "cells": deepcopy(cells),
            "source_specific_references_bound": 0, "source_specific_references_approved": 0,
            "additional_human_answer_ratings_assigned": 0,
            "purpose": "rule-driven source binding; targeted unresolved author decisions, not 140 extra response ratings",
            "models_or_ratings_inspected": False, "methods_frozen": False,
            "paid_start_authorized": False}
