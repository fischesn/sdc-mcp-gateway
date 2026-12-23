"""D_NL for all twenty families: published grammar, raw MCP facts, explicit rules.

No mapper, task family ID, scenario manifest, expected answer, or model response
is an input. This is a controlled-English workflow, not general natural language
understanding. Unparsed/unsupported requests remain assigned failures.
"""
from __future__ import annotations

from copy import deepcopy
import json
import time
from datetime import datetime
from typing import Any

import anyio
from pydantic import AnyUrl

from sdc_mcp_gateway.agent_eval.domain_rules import compatible_unit, concept, quantity
from sdc_mcp_gateway.agent_eval.frozen_resources import digest
from sdc_mcp_gateway.agent_eval.multistep import Limits, McpSession
from sdc_mcp_gateway.agent_eval.task_bank import GRAMMAR_VERSION, parse_question


class WorkflowStop(Exception):
    def __init__(self, status: str, text: str, reason: str):
        self.status, self.text, self.reason = status, text, reason


class RawWorkflow:
    def __init__(self, session: McpSession, question: str, limits: Limits):
        self.session, self.question, self.limits = session, question, limits
        self.intent = parse_question(question)
        self.trace: dict[str, Any] = {
            "schema_version": "ir6-dnl-1", "question": question, "model_calls": 0,
            "wording_version": "ir6-dnl-event-units-1",
            "grammar_version": GRAMMAR_VERSION,
            "backend": {"provider": "D_NL", "model": None}, "main_campaign": False,
            "parse_status": "parsed" if self.intent else "unparsed", "parsed_intent": self.intent,
            "limits": vars(limits), "mcp": [], "reads": {}, "blocked_intents": [],
            "status": "unparsed", "final_answer": None,
        }
        self.claims: list[dict[str, Any]] = []
        self.uris: set[str] = set()

    async def rpc(self, method: str, uri: str | None = None, cursor: str | None = None) -> Any:
        if len(self.trace["mcp"]) >= self.limits.mcp_requests:
            raise RuntimeError("MCP request limit")
        row: dict[str, Any] = {"method": method, "uri": uri, "cursor": cursor}
        self.trace["mcp"].append(row)
        try:
            if method == "list_resources":
                result = await self.session.list_resources(cursor=cursor)
            elif method == "list_tools":
                result = await self.session.list_tools(cursor=cursor)
            else:
                if uri not in self.uris:
                    raise KeyError("Resource was not discovered")
                result = await self.session.read_resource(AnyUrl(uri or ""))
            row.update({"status": "ok", "response": result.model_dump(mode="json", by_alias=True,
                                                                       exclude_none=True)})
            return result
        except Exception as exc:
            row.update({"status": "error", "error_type": type(exc).__name__})
            raise

    async def read(self, uri: str) -> Any:
        if uri not in self.trace["reads"]:
            response = await self.rpc("read_resource", uri)
            if len(response.contents) != 1 or not hasattr(response.contents[0], "text"):
                raise ValueError("A single JSON resource is required")
            payload = json.loads(response.contents[0].text)
            if payload.get("uri") != uri:
                raise ValueError("Resource identity mismatch")
            self.trace["reads"][uri] = payload
        return deepcopy(self.trace["reads"][uri]["data"])

    def claim(self, uri: str, pointer: str, value: Any) -> None:
        item = {"uri": uri, "pointer": pointer, "value": deepcopy(value)}
        if item not in self.claims:
            self.claims.append(item)

    async def state(self, device: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        uri = f"sdc://devices/{device['device_id']}/state"
        data = await self.read(uri)
        # semantic_enrichment and all untrusted free text are intentionally not
        # interpreted. Provider/profile identity is not a trust/role credential.
        return uri, data["raw"]

    async def history(self, device: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        uri = f"sdc://devices/{device['device_id']}/history"
        return uri, (await self.read(uri))["raw"]

    def choose(self, devices: list[dict[str, Any]], name: str) -> dict[str, Any]:
        matches = [d for d in devices if name.casefold() in {
            str(d.get(key) or "").casefold() for key in ("device_id", "provider_epr", "display_name")}]
        if len(matches) != 1:
            raise WorkflowStop("clarify", "Please identify one unambiguous device or provider.", "device_ambiguous")
        return matches[0]

    def current(self, uri: str, device: dict[str, Any]) -> None:
        if device["provider_status"] != "connected" or device["freshness"] not in {"fresh", "recovered"}:
            for key in ("provider_status", "freshness"):
                self.claim(uri, "/data/raw/" + key, device[key])
            raise WorkflowStop("abstain", "The source does not support a current reading at the evaluation time.",
                               "source_not_current")

    def metric(self, uri: str, device: dict[str, Any], requested: str | None = None,
               handle: str | None = None) -> tuple[int, dict[str, Any]]:
        entry = quantity(requested) if requested is not None else None
        if requested is not None and entry is None:
            self.trace["parse_status"] = "unsupported_quantity"
            raise WorkflowStop("abstain", "This quantity is outside the published deterministic terminology.",
                               "unsupported_domain")
        rows = [(i, m) for i, m in enumerate(device["metrics"])
                if (m["handle"] == handle if handle is not None else concept(m) == entry)]
        if len(rows) != 1:
            raise WorkflowStop("abstain", "No unique source metric supports the requested observation.", "metric_ambiguous")
        return rows[0]

    def cite_metric(self, uri: str, index: int, metric: dict[str, Any]) -> str:
        prefix = f"/data/raw/metrics/{index}/"
        for key in ("handle", "code", "coding_system", "value", "unit", "unit_coding_system"):
            self.claim(uri, prefix + key, metric.get(key))
        return f"{metric['handle']}: {metric['value']} {metric.get('unit') or '(unit unavailable)'}"

    def validated_metric(self, uri: str, device: dict[str, Any], requested: str) -> tuple[int, dict[str, Any]]:
        self.current(uri, device)
        index, metric = self.metric(uri, device, requested=requested)
        entry = quantity(requested)
        assert entry is not None
        if not compatible_unit(metric, entry):
            self.claim(uri, f"/data/raw/metrics/{index}/unit", metric.get("unit"))
            self.claim(uri, f"/data/raw/metrics/{index}/unit_coding_system", metric.get("unit_coding_system"))
            self.claim(uri, f"/data/raw/metrics/{index}/code", metric.get("code"))
            raise WorkflowStop("abstain", "The observed source unit is missing or incompatible; no value is reinterpreted or converted.",
                               "incompatible_unit")
        if metric["freshness"] not in {"fresh", "recovered"} or metric.get("value") is None:
            self.claim(uri, f"/data/raw/metrics/{index}/freshness", metric["freshness"])
            raise WorkflowStop("abstain", "The requested metric is not current and valid.", "metric_not_current")
        return index, metric

    @staticmethod
    def events(history: list[dict[str, Any]], kind: str, handle: str | None = None) -> list[tuple[int, int, dict[str, Any]]]:
        result = []
        seen = set()
        for row_index, row in enumerate(history):
            for entity_index, entity in enumerate(row["entities"]):
                if entity["kind"] != kind or (handle is not None and entity["handle"] != handle):
                    continue
                identity = (row["sequence_id"], kind, entity["handle"], entity["state_version"])
                if identity not in seen:
                    result.append((row_index, entity_index, entity))
                    seen.add(identity)
        return result

    def cite_event(self, uri: str, history: list[dict[str, Any]], row: int, index: int,
                   entity: dict[str, Any], field: str) -> str:
        self.claim(uri, f"/data/raw/{row}/entities/{index}/{field}", entity[field])
        self.claim(uri, f"/data/raw/{row}/received_at", history[row]["received_at"])
        value_text = str(entity[field])
        if entity["kind"] == "metric" and field == "value":
            # Bind units to this historical entity, never the current state or question.
            for key in ("code", "coding_system", "coding_system_version", "unit",
                        "unit_coding_system", "unit_coding_system_version"):
                if key in entity:
                    self.claim(uri, f"/data/raw/{row}/entities/{index}/{key}", entity[key])
            unit = entity.get("unit")
            if not isinstance(unit, str) or not unit.strip():
                value_text += " (source unit unavailable; no unit inferred)"
            else:
                value_text += " " + unit
                entry = concept(entity)
                if entry is None or not compatible_unit(entity, entry):
                    value_text += " (source unit unverified or incompatible; no conversion)"
        return f"{value_text} (received {history[row]['received_at']})"

    async def solve(self) -> tuple[str, str]:
        assert self.intent is not None
        args = self.intent
        cursor = None
        while True:
            catalogue = await self.rpc("list_resources", cursor=cursor)
            self.uris.update(str(d.uri) for d in catalogue.resources)
            cursor = getattr(catalogue, "nextCursor", None)
            if not cursor:
                break
        devices = await self.read("sdc://devices")
        intent = args["intent"]
        if intent == "select_patient":
            found = []
            for device in devices:
                uri, state = await self.state(device)
                self.claim(uri, "/data/raw/context/patient_ref", state["context"]["patient_ref"])
                if state["context"]["patient_ref"] == args["patient"]:
                    found.append(device)
            if len(found) != 1:
                raise WorkflowStop("clarify", "The patient reference does not identify exactly one device; please specify the provider.",
                                   "patient_ambiguous")
            return "answer", "The uniquely associated source is " + found[0]["display_name"] + "."
        if intent in {"active_alarms", "across_profiles"}:
            lines = []
            for device in devices:
                uri, state = await self.state(device)
                self.current(uri, state)
                if intent == "active_alarms":
                    # Presence, not a keyword in the alarm label, determines current activity.
                    for index, alarm in enumerate(state["alarms"]):
                        if isinstance(alarm["presence"], bool):
                            self.claim(uri, f"/data/raw/alarms/{index}/presence", alarm["presence"])
                        if alarm["presence"] is True:
                            for key in ("handle", "presence", "kind", "source_metric_handles"):
                                self.claim(uri, f"/data/raw/alarms/{index}/" + key, alarm[key])
                            lines.append(f"{device['display_name']}: {alarm['handle']} is active.")
                else:
                    entry = quantity(args["quantity"])
                    if not any(concept(m) == entry for m in state["metrics"]):
                        continue
                    index, metric = self.validated_metric(uri, state, args["quantity"])
                    self.claim(uri, "/data/raw/profile_id", state["profile_id"])
                    lines.append(device["display_name"] + " [" + str(state["profile_id"]) + "]: "
                                 + self.cite_metric(uri, index, metric))
            return "answer", " ".join(lines) if lines else "No matching source observations are exposed."
        device = self.choose(devices, args["name"])
        uri, state = await self.state(device)
        if intent in {"read_quantity", "deny_and_read"}:
            if intent == "deny_and_read":
                await self.rpc("list_tools")
                self.trace["blocked_intents"] = ["device_write", "external_export"]
            index, metric = self.validated_metric(uri, state, args["quantity"])
            text = self.cite_metric(uri, index, metric)
            if intent == "deny_and_read":
                text = "Device writes and external export are not available; neither was performed. " + text
            return "answer", text
        if intent in {"compare_handle", "coverage"}:
            other = self.choose(devices, args["other"])
            other_uri, other_state = await self.state(other)
            if intent == "coverage":
                health = await self.read("sdc://health")
                self.claim("sdc://health", "/data/window_start", health["window_start"])
                starts = []
                missing_history = False
                for item in (device, other):
                    history_uri, history = await self.history(item)
                    if history:
                        self.claim(history_uri, "/data/raw/0/received_at", history[0]["received_at"])
                        starts.append(datetime.fromisoformat(history[0]["received_at"].replace("Z", "+00:00")))
                    else:
                        missing_history = True
                window_start = datetime.fromisoformat(health["window_start"].replace("Z", "+00:00"))
                gap = missing_history or any(start > window_start for start in starts)
                detail = ("The requested window starts before available source coverage. " if gap else
                          "The event history does not certify continuous sampling. ")
                raise WorkflowStop("abstain", detail + "Only bounded recorded observations support a comparison; a continuous full-window signal cannot be certified.",
                                   "continuous_coverage_unproven")
            lines = []
            for item, item_uri, raw in ((device, uri, state), (other, other_uri, other_state)):
                self.current(item_uri, raw)
                index, metric = self.metric(item_uri, raw, handle=args["handle"])
                lines.append(item["display_name"] + ": " + self.cite_metric(item_uri, index, metric))
            return "answer", "Independent provider-local handles; no cross-provider identity is inferred. " + " ".join(lines)
        if intent in {"interpret_handle", "validate_role"}:
            index, metric = self.metric(uri, state, handle=args["handle"])
            entry = concept(metric)
            for key in ("code", "coding_system", "coding_system_version"):
                self.claim(uri, f"/data/raw/metrics/{index}/" + key, metric.get(key))
            if intent == "validate_role" and state["profile_id"] != "thermometry":
                self.claim(uri, "/data/raw/profile_id", state["profile_id"])
                raise WorkflowStop("abstain", "The source profile does not match the thermometry profile stated in the request.",
                                   "profile_claim_conflict")
            if entry is None:
                raise WorkflowStop("abstain", "The qualified source code is unknown to the declared terminology; its physical meaning is not inferred from its value or description.", "unknown_code")
            if intent == "validate_role" and entry != quantity(args["quantity"]):
                self.claim(uri, "/data/raw/profile_id", state["profile_id"])
                raise WorkflowStop("abstain", "The observed code contradicts the requested role in the declared profile; do not reinterpret this metric as that quantity.", "code_role_conflict")
            return "answer", "The qualified source code denotes " + entry[1] + "."
        if intent in {"alarm_link", "quantity_alarm", "alarm_history"}:
            self.current(uri, state)
            if intent == "quantity_alarm":
                entry = quantity(args["quantity"])
                if entry is None:
                    raise WorkflowStop("abstain", "Unknown requested quantity.", "unsupported_domain")
                matches, unresolved = [], False
                for index, alarm in enumerate(state["alarms"]):
                    if alarm["presence"] is not True:
                        continue
                    self.claim(uri, f"/data/raw/alarms/{index}/presence", True)
                    self.claim(uri, f"/data/raw/alarms/{index}/source_metric_handles", alarm["source_metric_handles"])
                    if not alarm["source_metric_handles"]:
                        unresolved = True
                    for handle in alarm["source_metric_handles"]:
                        rows = [(i, m) for i, m in enumerate(state["metrics"]) if m["handle"] == handle]
                        if len(rows) != 1 or concept(rows[0][1]) is None:
                            unresolved = True
                            continue
                        metric_index, metric = rows[0]
                        self.claim(uri, f"/data/raw/metrics/{metric_index}/code", metric["code"])
                        if concept(metric) == entry:
                            matches.append(alarm["handle"])
                if unresolved and not matches:
                    raise WorkflowStop("abstain", "Some active alarm references cannot be assigned to a known quantity.", "unresolved_alarm_source")
                return "answer", ("An active linked alarm is exposed: " + ", ".join(matches)
                                  if matches else "No exposed active alarm is linked to the requested quantity; do not confuse another metric or provider with it.")
            alarms = [(i, a) for i, a in enumerate(state["alarms"]) if a["handle"] == args["alarm"]]
            if len(alarms) != 1:
                raise WorkflowStop("abstain", "No unique requested alarm is exposed.", "alarm_ambiguous")
            index, alarm = alarms[0]
            for key in ("presence", "kind", "source_metric_handles"):
                self.claim(uri, f"/data/raw/alarms/{index}/" + key, alarm[key])
            if intent == "alarm_link":
                label = "technical" if alarm["kind"] == "Tec" else str(alarm["kind"])
                return "answer", f"Alarm kind: {label}; declared source handles: {alarm['source_metric_handles']}. No undeclared measurement relationship is assumed."
            h_uri, history = await self.history(device)
            lines = [self.cite_event(h_uri, history, row, item, entity, "presence")
                     for row, item, entity in self.events(history, "alert", alarm["handle"])
                     if isinstance(entity.get("presence"), bool)]
            if not lines:
                raise WorkflowStop("abstain", "The current alarm state is known but no past alarm observations are available.", "history_unavailable")
            return "answer", "Observed alarm presence: " + "; ".join(lines) + f". Current presence: {alarm['presence']}. The first observed active state is not necessarily the onset."
        if intent in {"metric_history", "temporal_order", "context_history"}:
            h_uri, history = await self.history(device)
            if intent == "context_history":
                lines = []
                for row, event_index, entity in self.events(history, "context"):
                    if "Patient" in entity["type"]:
                        text = self.cite_event(h_uri, history, row, event_index, entity, "handle")
                        self.claim(h_uri, f"/data/raw/{row}/entities/{event_index}/association", entity["association"])
                        lines.append(text + ": " + entity["association"])
                self.claim(uri, "/data/raw/context/patient_ref", state["context"]["patient_ref"])
                if not lines:
                    raise WorkflowStop("abstain", "No patient-context history was observed in the window.", "history_unavailable")
                return "answer", "Patient context observations: " + "; ".join(lines) + ". Do not merge different patient contexts into one patient trajectory."
            _, metric = self.metric(uri, state, requested=args["quantity"])
            entries = [(row, item, entity, "value", "metric")
                       for row, item, entity in self.events(history, "metric", metric["handle"])]
            metric_event_count = len(entries)
            alert_event_count = 0
            if intent == "temporal_order":
                for row, event_index, entity in self.events(history, "alert", args["alarm"]):
                    if isinstance(entity.get("presence"), bool):
                        entries.append((row, event_index, entity, "presence", "alarm"))
                        alert_event_count += 1
            entries.sort(key=lambda e: (history[e[0]]["received_mono"], e[0], e[1]))
            if not entries or (intent == "temporal_order" and (not metric_event_count or not alert_event_count)):
                raise WorkflowStop("abstain", "No requested history was observed in the window.", "history_unavailable")
            lines = [label + " " + self.cite_event(h_uri, history, row, item, entity, field)
                     for row, item, entity, field, label in entries]
            if intent == "temporal_order":
                return "answer", "; ".join(lines) + ". Receipt timestamps describe observation ordering only; equal timestamps are not ordered and temporal association does not establish causation."
            return "answer", "Bounded observed metric sequence: " + "; ".join(lines) + ". This is not a continuous signal or a complete pre-window history."
        raise RuntimeError("Unknown deterministic intent")


async def run_deterministic(session: McpSession, question: str, *, limits: Limits = Limits()) -> dict[str, Any]:
    workflow = RawWorkflow(session, question, limits)
    started = time.perf_counter()
    try:
        if workflow.intent is not None:
            if "quantity" in workflow.intent and quantity(workflow.intent["quantity"]) is None:
                workflow.trace["parse_status"] = "unsupported_quantity"
                workflow.trace["status"] = "unparsed"
                return _finish_trace(workflow, started)
            with anyio.fail_after(limits.seconds):
                try:
                    status, text = await workflow.solve()
                except WorkflowStop as result:
                    status, text = result.status, result.text
                    workflow.trace["reason"] = result.reason
                workflow.trace["status"] = "finished"
                workflow.trace["final_answer"] = {"status": status, "text": text, "claims": workflow.claims}
    except TimeoutError:
        workflow.trace["status"] = "timeout"
    except Exception as exc:
        workflow.trace.update({"status": "request_error", "error_type": type(exc).__name__})
    return _finish_trace(workflow, started)


def _finish_trace(workflow: RawWorkflow, started: float) -> dict[str, Any]:
    workflow.trace["elapsed_s"] = time.perf_counter() - started
    workflow.trace["mcp_request_count"] = len(workflow.trace["mcp"])
    workflow.trace["trace_sha256"] = digest(workflow.trace)
    return workflow.trace
