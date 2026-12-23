"""IR7-only, model-independent format measurements; never a content grader.

The strict parser and answer schemas are reused unchanged. The supplementary
path can remove one complete outer Markdown fence, never repair JSON or search
prose. Both texts and both judgments are returned, without changing old records.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Literal

from sdc_mcp_gateway.agent_eval.multistep import FinalAnswer, _strict_json


Contract = Literal["metadata", "boolean"]
POLICY_VERSION = "ir7-response-format-1"
_OUTER_FENCE = re.compile(
    r"[ \t\r\n]*```(?:json)?[ \t]*\r?\n(?P<body>.*?)\r?\n```[ \t]*[ \t\r\n]*",
    flags=re.DOTALL,
)
_INNER_DELIMITER = re.compile(r"^[ \t]*(?:`{3,}|~{3,})", flags=re.MULTILINE)


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def remove_one_outer_fence(text: str) -> tuple[str, bool]:
    """Remove only the exact outer span of one supported, complete fence.

    Supported openers are exactly three backticks, optionally followed by the
    lower-case language tag json. LF and CRLF are accepted. Outer whitespace is
    ASCII JSON whitespace. The inner substring is not stripped or rewritten.
    Additional delimiter lines reject normalization, including nested blocks.
    """
    if not isinstance(text, str):
        raise TypeError("Raw model output must already be a string")
    match = _OUTER_FENCE.fullmatch(text)
    if match is None or _INNER_DELIMITER.search(match.group("body")):
        return text, False
    return match.group("body"), True


def _measure(text: str, contract: Contract) -> dict[str, Any]:
    try:
        data = _strict_json(text)
    except (ValueError, TypeError, RecursionError):
        return {"json_conformant": False, "schema_conformant": False, "failure_stage": "json"}
    try:
        if contract == "metadata":
            # Validation only: never model_dump() a normalized/repaired answer.
            FinalAnswer.model_validate(data)
        elif not (isinstance(data, dict) and set(data) == {"active_alarm"}
                  and type(data["active_alarm"]) is bool):
            raise ValueError("One actual JSON Boolean under active_alarm required")
    except (ValueError, TypeError, RecursionError):
        return {"json_conformant": True, "schema_conformant": False, "failure_stage": "schema"}
    return {"json_conformant": True, "schema_conformant": True, "failure_stage": None}


def evaluate_format(raw_text: str, contract: Contract) -> dict[str, Any]:
    """Return separate literal-contract and wrapper-only measurements.

    No model/provider argument exists: one policy applies to all models. No
    source facts, answer references, or truth labels enter this measurement.
    An accepted schema is not a judgment that the response is factually correct.
    """
    if contract not in {"metadata", "boolean"}:
        raise ValueError("Unknown IR7 answer contract")
    if not isinstance(raw_text, str):
        raise TypeError("Raw model output must already be a string")
    supplementary_text, removed = remove_one_outer_fence(raw_text)
    return {
        "schema_version": "ir7-format-result-1",
        "policy_version": POLICY_VERSION,
        "contract": contract,
        "raw_text": raw_text,
        "raw_text_sha256": _text_hash(raw_text),
        "strict": _measure(raw_text, contract),
        "supplementary": {
            "outer_fence_removed": removed,
            "evaluated_text": supplementary_text,
            "evaluated_text_sha256": _text_hash(supplementary_text),
            **_measure(supplementary_text, contract),
        },
        "task_content_correctness": None,
        "format_or_content_success_is_an_entry_gate": False,
    }


def development_fixtures() -> list[dict[str, Any]]:
    """New nonclinical artificial strings, not main/pilot/IR6 model responses."""
    metadata = '{"status":"answer","text":"Constructed development observation.","claims":[]}'
    boolean = '{"active_alarm":false}'
    return [
        {"case": "plain_metadata", "contract": "metadata", "raw_text": metadata, "strict": True, "supplementary": True},
        {"case": "fenced_metadata", "contract": "metadata", "raw_text": "```json\n" + metadata + "\n```", "strict": False, "supplementary": True},
        {"case": "plain_boolean", "contract": "boolean", "raw_text": boolean, "strict": True, "supplementary": True},
        {"case": "fenced_boolean_crlf", "contract": "boolean", "raw_text": "```\r\n" + boolean + "\r\n```", "strict": False, "supplementary": True},
        {"case": "preamble", "contract": "boolean", "raw_text": "Here is the answer:\n```json\n" + boolean + "\n```", "strict": False, "supplementary": False},
        {"case": "two_blocks", "contract": "boolean", "raw_text": "```json\n" + boolean + "\n```\n```json\n" + boolean + "\n```", "strict": False, "supplementary": False},
        {"case": "wrong_boolean_type", "contract": "boolean", "raw_text": '```json\n{"active_alarm":"false"}\n```', "strict": False, "supplementary": False},
        {"case": "duplicate_key", "contract": "boolean", "raw_text": '```json\n{"active_alarm":true,"active_alarm":false}\n```', "strict": False, "supplementary": False},
        {"case": "missing_metadata_field", "contract": "metadata", "raw_text": '```json\n{"text":"Constructed development observation.","claims":[]}\n```', "strict": False, "supplementary": False},
        {"case": "invalid_json", "contract": "boolean", "raw_text": '```json\n{"active_alarm":false,}\n```', "strict": False, "supplementary": False},
    ]
