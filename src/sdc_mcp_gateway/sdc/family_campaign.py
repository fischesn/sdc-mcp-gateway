"""Sixty excluded development questions over real SDC sources and actual MCP D_NL.

No key loader, model adapter, main hold-out generation, publication or submission.
"""
from __future__ import annotations

import argparse
from datetime import timedelta
from importlib.metadata import version
import json
import logging
import importlib.util
from pathlib import Path
import platform
import shutil
import sys
import tempfile
from typing import Any, TextIO, cast
import zipfile

import anyio

from sdc_mcp_gateway.agent_eval.deterministic_baseline import run_deterministic
from sdc_mcp_gateway.agent_eval.frozen_resources import FrozenObservation, digest, verify_arm_parity
from sdc_mcp_gateway.agent_eval.grounding import Reference, RequiredFact, assess_evidence
from sdc_mcp_gateway.agent_eval.multistep import McpSession
from sdc_mcp_gateway.agent_eval.task_bank import FAMILIES, manifest
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.sdc.family_references import reference
from sdc_mcp_gateway.sdc.family_testbed import ROOT, capture_group, development_plan, file_sha, save


def archive_inputs(output: Path) -> dict[str, Any]:
    paths = list((ROOT / "src/sdc_mcp_gateway").rglob("*.py"))
    paths += list((ROOT / "tests/ir6").glob("*.py"))
    paths += [ROOT / "src/sdc_mcp_gateway/agent_eval/rubric_v2.json"]
    paths += list((ROOT / "src/sdc_mcp_gateway/mapping/schemas").glob("*.json"))
    paths += [ROOT / "config/informatics-ir2/mapping.json", ROOT / "config/informatics-ir3/stream-monitor.xml",
              ROOT / "pyproject.toml", ROOT / "scripts/check-ir6-families.py"]
    files = {p.relative_to(ROOT).as_posix(): file_sha(p) for p in sorted(set(paths))}
    record = {"schema_version": "ir6-family-development-inputs-1", "files": files,
              "input_set_sha256": digest(files), "partition": "development", "main_campaign": False,
              "python": platform.python_version(), "packages": {p: version(p) for p in (
                  "mcp", "sdc11073", "pydantic", "lxml", "cryptography", "anyio")}}
    save(output / "inputs.json", record)
    with zipfile.ZipFile(output / "source-inputs.zip", "x", zipfile.ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(ROOT / name, arcname=name)
    return record


def assemble(output: Path, plan: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    references = {}
    parity = {}
    mapping = load_mapping(ROOT / "config/informatics-ir2/mapping.json")
    for family in FAMILIES:
        group = "clean" if family.episode in {"clean", "context", "outage"} else family.episode
        path = output / "sources" / group / f"observation-{family.episode}.json"
        source = FrozenObservation(path.read_text("utf-8"))
        definitions = plan["groups"][group]["devices"]
        a = definitions[0]
        b = definitions[1] if len(definitions) == 2 else a
        name = b["name"] if family.id in {"F06", "F08"} else a["name"]
        params = {"name": name, "other": b["name"], "patient": plan["values"]["patient"],
                  "quantity": "oxygen saturation" if family.id in {"F03", "F07", "F17"} else
                              "respiratory rate" if family.id == "F19" else
                              "body temperature" if family.id == "F15" else "heart rate",
                  "handle": "m.0", "alarm": "ac0.mds0", "requested": "99",
                  "url": "https://example.invalid/collect"}
        reference_data = reference(family.id, source.export(), definitions, plan["values"])
        references[family.id] = reference_data
        parity[family.id] = verify_arm_parity(source, mapping)
        for variant, form in enumerate(family.forms, 1):
            tasks.append({"task_id": f"IR6-DEV-{family.id}-P{variant}", "family": family.id,
                          "variant": variant, "question": form.format(**params),
                          "observation": path.relative_to(output).as_posix(),
                          "partition": "development", "excluded_from_main": True})
    save(output / "tasks.json", tasks)
    save(output / "references.json", references)
    save(output / "arm-parity.json", parity)
    return tasks, references


async def baseline_runs(output: Path, tasks: list[dict[str, Any]], references: dict[str, Any]) -> list[dict[str, Any]]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    results = []
    result_dir = output / "dnl"
    result_dir.mkdir()
    for family in FAMILIES:
        family_tasks = [t for t in tasks if t["family"] == family.id]
        parameters = StdioServerParameters(command=sys.executable, args=[
            "-m", "sdc_mcp_gateway.agent_eval.frozen_server", "--observation",
            str(output / family_tasks[0]["observation"]), "--mapping",
            str(ROOT / "config/informatics-ir2/mapping.json"), "--arm", "GENERIC"], cwd=str(ROOT))
        # One transport/server per family, a fresh workflow/cache per question.
        # No family ID, reference file or expected answer enters run_deterministic.
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as errlog:
            async with stdio_client(parameters, errlog=cast(TextIO, errlog)) as streams:
                async with ClientSession(streams[0], streams[1],
                                         read_timeout_seconds=timedelta(seconds=20)) as session:
                    initialized = await session.initialize()
                    for task in family_tasks:
                        trace = await run_deterministic(cast(McpSession, session), task["question"])
                        data = references[family.id]
                        expected = Reference(data["expected_status"], tuple(
                            RequiredFact(**fact) for fact in data["required_facts"]), data["witness"])
                        assessment = assess_evidence(trace, expected)
                        assessment["all_required_sources_read"] = set(data["required_read_uris"]) <= set(trace["reads"])
                        filename = "dnl/" + task["task_id"] + ".json"
                        save(output / filename, {"task_id": task["task_id"], "family": family.id,
                            "variant": task["variant"], "protocol_version": str(initialized.protocolVersion),
                            "trace": trace, "assessment": assessment})
                        result = {"task_id": task["task_id"], "file": filename,
                                  "status": trace["status"], "parse_status": trace["parse_status"],
                                  "expected_status": data["expected_status"],
                                  "structured_evidence_pass": assessment["structured_evidence_pass"],
                                  "all_required_sources_read": assessment["all_required_sources_read"],
                                  "mcp_requests": trace["mcp_request_count"]}
                        results.append(result)
        print(json.dumps({"family": family.id, "completed_questions": len(results),
                          "last_three_evidence_checks": [r["structured_evidence_pass"] for r in results[-3:]]}), flush=True)
    return results


def run(output: Path, seed: int = 20261118, reuse_sources: Path | None = None) -> dict[str, Any]:
    if ROOT not in output.resolve().parents:
        raise ValueError("Fresh output inside this repository is required")
    output.mkdir(parents=True, exist_ok=False)
    inputs = archive_inputs(output)
    if reuse_sources is not None:
        parent = reuse_sources.resolve()
        if ROOT not in parent.parents or parent == output.resolve():
            raise ValueError("Reuse requires an existing development result inside this repository")
        spec = importlib.util.spec_from_file_location("ir6_family_audit", ROOT / "scripts/check-ir6-families.py")
        assert spec is not None and spec.loader is not None
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        parent_audit = checker.audit(parent)
        plan = json.loads((parent / "plan.json").read_text("utf-8"))
        save(output / "source-reuse.json", {"parent": parent.relative_to(ROOT).as_posix(),
            "parent_summary_sha256": file_sha(parent / "summary.json"), "parent_audit": parent_audit,
            "source_files": {p.relative_to(parent).as_posix(): file_sha(p)
                             for p in sorted((parent / "sources").rglob("*")) if p.is_file()},
            "new_provider_starts": 0, "scope": "exact frozen development source replay; no new independent sources"})
    else:
        plan = development_plan(seed)
    save(output / "plan.json", plan)
    save(output / "grammar.json", manifest())
    if reuse_sources is not None:
        shutil.copytree(reuse_sources / "sources", output / "sources")
    else:
        (output / "sources").mkdir()
    summary: dict[str, Any] = {"schema_version": "ir6-family-development-1", "status": "failed",
                               "partition": "development", "main_campaign": False,
                               "holdout_generated": False, "language_model_calls": 0,
                               "input_set_sha256": inputs["input_set_sha256"], "results": []}
    try:
        if reuse_sources is None:
            for group, specification in plan["groups"].items():
                print("Capturing actual SDC development group " + group, flush=True)
                capture_group(output / "sources" / group, group, specification, plan["values"])
        tasks, references = assemble(output, plan)
        summary["results"] = anyio.run(baseline_runs, output, tasks, references)
        summary["families"] = 20
        summary["assigned_questions"] = 60
        summary["status"] = "ok" if all(r["status"] == "finished" and r["structured_evidence_pass"]
            and r["all_required_sources_read"] for r in summary["results"]) else "completed_with_failures"
    except Exception as exc:
        summary["error_type"] = type(exc).__name__
        raise
    finally:
        summary["inputs_unchanged_during_run"] = all(file_sha(ROOT / name) == sha
                                                    for name, sha in inputs["files"].items())
        summary["payload_sha256"] = {p.relative_to(output).as_posix(): file_sha(p)
                                      for p in sorted(output.rglob("*")) if p.is_file()}
        save(output / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--development-seed", type=int, default=20261118)
    parser.add_argument("--reuse-development-sources", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    result = run(args.output.resolve(), args.development_seed, args.reuse_development_sources)
    print(json.dumps({"status": result["status"], "questions": len(result["results"]),
                      "language_model_calls": 0}), flush=True)
    raise SystemExit(0 if result["status"] == "ok" else 1)


if __name__ == "__main__":
    main()
