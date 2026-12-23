from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path
import platform
import os
import shutil
import subprocess
import tempfile
from typing import Any

from sdc_mcp_gateway.sdc.protocol_testbed import ProtocolTestbedConfig, run_protocol_testbed
from sdc_mcp_gateway.sdc.sdcri_testbed import SDCriTestbedConfig, run_sdcri_testbed

CONFIG = Path("config/informatics-ir2")
ROOT = Path(__file__).resolve().parents[3]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def assess(
    report: dict[str, Any], concepts: list[dict[str, Any]],
    *, negative: list[dict[str, Any]] | None = None, legacy: bool = False,
) -> dict[str, Any]:
    rows = report["observed_metrics"]
    errors: list[str] = []
    if legacy:
        if len(rows) != 11 or any(r["mapped"] for r in rows):
            errors.append("Original Java example must remain 0/11")
        expected_count = 11
    elif negative is not None:
        expected_count = len(negative)
        by_handle = {row["handle"]: row for row in rows}
        for case in negative:
            row = by_handle.get(case["handle"])
            if row is None or row["mapping_state"] != case["expected_state"]:
                errors.append("Wrong negative status: " + case["id"])
            if row is not None and (row["mapped"] or row["semantic_name"] is not None):
                errors.append("False semantic assertion: " + case["id"])
    else:
        expected_count = len(concepts)
        by_code = {row["code"]: row for row in rows}
        for concept in concepts:
            row = by_code.get(concept["code"])
            if row is None:
                errors.append("Missing concept " + concept["code"])
                continue
            for field, expected in [
                ("mapped", True),
                ("semantic_name", concept["expected_semantic_name"]),
                ("coding_system", concept["coding_system"]),
                ("unit", concept["unit"]),
                ("unit_coding_system", concept["unit_coding_system"]),
                ("mapping_state", "mapped"),
            ]:
                if row[field] != expected:
                    errors.append(concept["code"] + ": wrong " + field)
            if Decimal(str(row["value"])) != Decimal(str(concept["value"])):
                errors.append(concept["code"] + ": wrong value")
        condition = next(
            (a for a in report["observed_alarms"] if a["handle"] == "ac0.mds0"), None
        )
        expected_code = concepts[0]["code"]
        if condition is None or condition["presence"] is not True:
            errors.append("Declared active alarm was not preserved")
        elif not any(
            row["handle"] in condition["source_metric_handles"] and row["code"] == expected_code
            for row in rows
        ):
            errors.append("Alarm source relation was not preserved")
    if len(rows) != expected_count or len({r["handle"] for r in rows}) != expected_count:
        errors.append("Missing, extra or duplicate observed metric handles")
    return {
        "passed": not errors, "errors": errors, "expected_elements": expected_count,
        "observed_elements": len(rows), "mapped_elements": sum(r["mapped"] for r in rows),
        "states": dict(Counter(r["mapping_state"] for r in rows)),
    }


def run_matrix(java: Path, classpath: Path, output: Path, selected: list[str] | None = None) -> dict[str, Any]:
    if not java.is_file() or not classpath.is_file():
        raise FileNotFoundError("Java executable and resolved SDCri classpath are required")
    catalog = json.loads((CONFIG / "concepts.json").read_text("utf-8"))
    negative = json.loads((CONFIG / "negative-cases.json").read_text("utf-8"))["cases"]
    profiles = sorted({c["profile"] for c in catalog["concepts"]})
    names = [f"{profile}-{variant}" for profile in profiles for variant in ("a", "b")]
    names += ["negative", "original-java"]
    if selected:
        if set(selected) - set(names):
            raise ValueError("Unknown selected cases")
        names = selected
    output.mkdir(parents=True, exist_ok=False)
    source_paths = sorted((ROOT / "src/sdc_mcp_gateway").rglob("*.py"))
    source_paths += sorted((ROOT / CONFIG).rglob("*"))
    source_paths += sorted((ROOT / "src/sdc_mcp_gateway/mapping/schemas").glob("*.json"))
    source_paths += [ROOT / "tests/test_ir2_semantics.py"]
    inputs = {str(p.relative_to(ROOT)).replace("\\", "/"): digest(p)
              for p in source_paths if p.is_file()}
    input_lock = hashlib.sha256(
        json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    baseline_commit = subprocess.run(
        ["git", "-c", f"safe.directory={ROOT}", "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    runtime_files: dict[str, str] = {}
    for index, token in enumerate(classpath.read_text("utf-8").strip().split(os.pathsep)):
        entry = Path(token)
        candidates = sorted(entry.rglob("*")) if entry.is_dir() else [entry]
        for candidate in candidates:
            if candidate.is_file():
                label = str(candidate.relative_to(entry)) if entry.is_dir() else entry.name
                runtime_files[f"{index}/{label}".replace("\\", "/")] = digest(candidate)
    manifest = {
        "schema_version": "ir2-input-lock-1", "created_at": datetime.now(UTC).isoformat(),
        "input_set_sha256": input_lock, "files": inputs,
        "git_base_commit": baseline_commit, "working_sources_identified_by_hashes": True,
        "python": platform.python_version(), "sdcri_version": "7.0.0",
        "sdcri_commit": "cc46b3b8e113c80ef4977920160b858ac72f1343",
        "selected_cases": names, "main_campaign": False,
        "java_runtime_files_sha256": runtime_files,
        "java_version": subprocess.run(
            [str(java), "-version"], capture_output=True, text=True, check=True,
        ).stderr.strip(),
    }
    save(output / "inputs.json", manifest)
    results: list[dict[str, Any]] = []
    for name in names:
        stacks = ["Java"] if name == "original-java" else ["Python", "Java"]
        for stack in stacks:
            item: dict[str, Any] = {"case": name, "stack": stack, "input_set_sha256": input_lock}
            try:
                raw_path = output / f"{stack.lower()}-{name}.json"
                mdib = CONFIG / "profiles" / f"{name}.xml"
                if stack == "Python":
                    whole = run_protocol_testbed(ProtocolTestbedConfig(
                        mapping_path=CONFIG / "mapping.json", output_path=raw_path,
                        profiles=(name,), repetitions=1, discovery_timeout_s=0.5,
                        mdib_paths={name: mdib},
                    ))
                    report = whole["profiles"][0]
                    item["discovery"] = report["discovery"]
                else:
                    config = SDCriTestbedConfig(
                        java_path=java, classpath_path=classpath,
                        mapping_path=CONFIG / "mapping.json", output_path=raw_path,
                        local_ip="127.0.0.1", repetitions=1, discovery_timeout_s=0.5,
                        profile_id=name,
                    )
                    with tempfile.TemporaryDirectory(prefix="sdc-ir2-overlay-") as temp:
                        if name != "original-java":
                            overlay = Path(temp)
                            (overlay / "provider1").mkdir()
                            shutil.copyfile(mdib, overlay / "provider1/mdib.xml")
                            config = replace(config, resource_overlay=overlay)
                        report = run_sdcri_testbed(config)
                    item["discovery"] = report["discovery"]
                expected = [c for c in catalog["concepts"]
                            if name.rsplit("-", 1)[0] == c["profile"]]
                item["assessment"] = assess(
                    report, expected, negative=negative if name == "negative" else None,
                    legacy=name == "original-java",
                )
                item["report"] = raw_path.name
                item["report_sha256"] = digest(raw_path)
            except Exception as exc:
                item["assessment"] = {"passed": False, "errors": [str(exc)]}
            results.append(item)
            save(output / "progress.json", {"input_set_sha256": input_lock, "cases": results})
            print(json.dumps({"case": name, "stack": stack,
                              "passed": item["assessment"]["passed"],
                              "errors": item["assessment"]["errors"]}), flush=True)
    unchanged = all(digest(ROOT / path) == expected for path, expected in inputs.items())
    positive = [r for r in results if r["case"] not in {"negative", "original-java"}]
    positives_observed = sum(r["assessment"].get("observed_elements", 0) for r in positive)
    mapped = sum(r["assessment"].get("mapped_elements", 0) for r in positive)
    result = {
        "schema_version": "ir2-semantic-matrix-1",
        "status": "ok" if unchanged and all(r["assessment"]["passed"] for r in results) else "failed",
        "created_at": datetime.now(UTC).isoformat(), "input_set_sha256": input_lock,
        "inputs_unchanged_during_run": unchanged,
        "scope": "controlled software-reference semantic profiles; not clinical validation",
        "profile_classes": len(profiles), "distinct_declared_concepts": len(catalog["concepts"]),
        "complete_matrix": not selected,
        "executed_profile_classes": sorted({
            r["case"].rsplit("-", 1)[0] for r in positive
        }),
        "variants_per_profile": 2, "positive_metric_observations": positives_observed,
        "positive_mapped_observations": mapped,
        "positive_coverage": mapped / positives_observed if positives_observed else None,
        "positive_cases_correct": sum(r["assessment"]["passed"] for r in positive),
        "false_semantic_assertions_in_negative_cases": sum(
            r["assessment"].get("mapped_elements", 0) for r in results
            if r["case"] in {"negative", "original-java"}
        ),
        "cases": results,
        "claim_boundaries": [
            "Read repetitions and profile variants are not additional independent devices.",
            "Java uses an explicit MDIB classpath resource overlay; no stack-source patch.",
            "Python restores declared alarm presence through its provider initialization API.",
            "Discovery and directed fallback are recorded, not conflated with semantic success.",
            "No LLM calls, continuous subscription tests, physical devices or clinical utility.",
            "Technical pilot only; clinical-author concept review remains pending before main campaign.",
        ],
    }
    save(output / "summary.json", result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="IR2 two-stack semantic profile matrix")
    parser.add_argument("--java", type=Path, required=True)
    parser.add_argument("--classpath", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", action="append", dest="cases")
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    report = run_matrix(args.java, args.classpath, args.output, args.cases)
    print(json.dumps({"status": report["status"], "cases": len(report["cases"])}), flush=True)
    if report["status"] != "ok":
        raise SystemExit(1)


if __name__ == "__main__":
    main()

