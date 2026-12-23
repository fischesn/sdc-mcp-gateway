"""Separate IR8 audit experiments; the frozen recorder/runtime remain unchanged."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any

from sdc_mcp_gateway.experiments.recorder import (
    JsonlRecorder, canonical_json, sha256_canonical, sha256_file, verify_hash_chain,
)
from sdc_mcp_gateway.models import AuditRecord


@dataclass(frozen=True)
class AuditCheckpoint:
    """An EXACT snapshot checkpoint whose authenticity is an external assumption.

    Merely saving this object next to the log does not make it trustworthy.
    Legitimate later appends need a newer checkpoint, not a silent acceptance.
    """
    record_count: int
    head_sha256: str | None

    def __post_init__(self) -> None:
        if type(self.record_count) is not int or self.record_count < 0:
            raise ValueError("Nonnegative integer record count required")
        if self.record_count == 0:
            if self.head_sha256 is not None:
                raise ValueError("Empty checkpoint must have no head")
        elif (not isinstance(self.head_sha256, str)
              or re.fullmatch(r"[0-9a-f]{64}", self.head_sha256) is None):
            raise ValueError("Nonempty checkpoint needs a SHA-256 head")


def verify_with_checkpoint(path: Path, checkpoint: AuditCheckpoint | None = None) -> dict[str, Any]:
    """Use the existing chain verifier, adding explicit completeness semantics.

    This supplementary verifier is not installed into the production gateway.
    Malformed JSON shapes/encoding are rejected rather than propagated as crashes.
    """
    try:
        chain = verify_hash_chain(path).model_dump()
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        chain = {"valid": False, "record_count": 0, "head_sha256": None,
                 "error_line": None, "reason": "unreadable_or_malformed_log",
                 "error_type": type(exc).__name__}
    matches: bool | None = None
    reason = chain["reason"]
    if checkpoint is not None:
        matches = (path.is_file() and chain["valid"]
                   and chain["record_count"] == checkpoint.record_count
                   and chain["head_sha256"] == checkpoint.head_sha256)
        if chain["valid"] and not matches:
            reason = ("missing_log" if not path.is_file() else
                      "checkpoint_count_mismatch" if chain["record_count"] != checkpoint.record_count
                      else "checkpoint_head_mismatch")
    return {"chain": chain, "checkpoint_matches": matches,
            "accepted": bool(chain["valid"] and (checkpoint is None or matches)),
            "completeness": "exact_snapshot_verified" if matches else "not_established",
            "reason": reason,
            "trust_scope": "caller must independently trust the checkpoint; no signature or remote guarantee"}


def _rechain(records: list[dict[str, Any]]) -> bytes:
    """Attacker capability control: hashes are unkeyed and can be recomputed."""
    previous = None
    result = []
    for index, original in enumerate(records):
        row = deepcopy(original)
        row.pop("record_sha256", None)
        row["chain_index"], row["previous_record_sha256"] = index, previous
        previous = row["record_sha256"] = sha256_canonical(row)
        result.append(canonical_json(row))
    return ("\n".join(result) + "\n").encode("utf-8")


def audit_matrix(output: Path) -> dict[str, Any]:
    output.mkdir(parents=True, exist_ok=False)
    baseline = output / "original.jsonl"
    recorder = JsonlRecorder(baseline, hash_chain=True)
    for index in range(4):
        recorder.write(AuditRecord(event_type="ir8_synthetic_control", status="ok",
                                   details={"event": index, "synthetic": True}))
    original = verify_hash_chain(baseline)
    checkpoint = AuditCheckpoint(original.record_count, original.head_sha256)
    checkpoint_path = output / "checkpoint-reference.json"
    checkpoint_path.write_text(json.dumps(asdict(checkpoint), indent=2) + "\n", "utf-8")
    lines = baseline.read_bytes().splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    edited = deepcopy(rows)
    edited[1]["status"] = "modified"
    plain_edit = b"".join(canonical_json(row).encode() + b"\n" for row in edited)
    variants: list[tuple[str, bytes | None, bool, bool]] = [
        ("original", baseline.read_bytes(), True, True),
        ("payload_change", plain_edit, False, False),
        ("insertion", lines[0] + lines[1] + lines[1] + b"".join(lines[2:]), False, False),
        ("inner_deletion", lines[0] + b"".join(lines[2:]), False, False),
        ("reordering", lines[0] + lines[2] + lines[1] + lines[3], False, False),
        ("tail_truncation", b"".join(lines[:3]), True, False),
        ("rollback_valid_prefix", b"".join(lines[:2]), True, False),
        ("empty_truncation", b"", True, False),
        ("whole_log_missing", None, True, False),
        ("payload_rehashed", _rechain(edited), True, False),
        ("reordering_rehashed", _rechain([rows[0], rows[2], rows[1], rows[3]]), True, False),
        ("valid_later_append", _rechain(rows + [rows[-1]]), True, False),
        ("invalid_json", b"".join(lines[:2]) + b"{broken\n", False, False),
        ("nonobject_json", b"[]\n", False, False),
        ("invalid_utf8", b"\xff\n", False, False),
        ("formatting_only", ("\n" + "\n\n".join(json.dumps(r, indent=0).replace("\n", " ")
                                               for r in rows) + "\n").encode(), True, True),
    ]
    evidence = []
    for name, content, expected_chain, expected_checkpoint in variants:
        path = baseline if name == "original" else output / (name + ".jsonl")
        if content is not None and name != "original":
            with path.open("xb") as stream:
                stream.write(content)
        unanchored = verify_with_checkpoint(path)
        anchored = verify_with_checkpoint(path, checkpoint)
        passed = (unanchored["chain"]["valid"] is expected_chain
                  and anchored["checkpoint_matches"] is expected_checkpoint)
        evidence.append({"case": name, "path": path.name,
                         "sha256": sha256_file(path) if path.is_file() else None,
                         "expected_chain_valid": expected_chain,
                         "expected_checkpoint_match": expected_checkpoint,
                         "unanchored": unanchored, "anchored": anchored, "passed": passed})
    forged_path = output / "payload_rehashed.jsonl"
    forged_chain = verify_hash_chain(forged_path)
    forged_checkpoint = AuditCheckpoint(forged_chain.record_count, forged_chain.head_sha256)
    forged = verify_with_checkpoint(forged_path, forged_checkpoint)
    # Demonstrate the limitation explicitly; this is NOT an attack detected by a same-store anchor.
    trust_control = {"case": "attacker_replaces_log_and_checkpoint",
                     "untrusted_checkpoint": asdict(forged_checkpoint),
                     "accepted_with_attacker_checkpoint": forged["accepted"],
                     "rejected_with_independently_held_checkpoint":
                         not verify_with_checkpoint(forged_path, checkpoint)["accepted"],
                     "passed": forged["accepted"] and
                         not verify_with_checkpoint(forged_path, checkpoint)["accepted"]}
    summary = {"schema_version": "ir8-audit-matrix-1", "checkpoint": asdict(checkpoint),
               "checkpoint_sha256": sha256_file(checkpoint_path),
               "checkpoint_trust": "experiment controller retained the original head in memory; file is an archival copy, not secure storage",
               "cases": evidence, "trust_control": trust_control,
               "passed": all(row["passed"] for row in evidence) and trust_control["passed"],
               "production_recorder_modified": False, "remote_security_claimed": False}
    (output / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", "utf-8")
    if not summary["passed"]:
        raise AssertionError("IR8 audit expectations failed; evidence retained")
    return summary
