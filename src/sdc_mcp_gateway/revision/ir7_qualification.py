"""IR7 request construction and pilot quotes; no HTTP or authorization side effects."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
from typing import Any

from sdc_mcp_gateway.revision.ir7_preparation import canonical, digest, interpretation_prompt


def validate_config(config: dict[str, Any]) -> None:
    expected = [("openai", "gpt-6.2-sol", "OPENAI_API_KEY"),
                ("gemini", "gemini-3.5-flash-lite", "GEMINI_API_KEY"),
                ("ollama_cloud", "gemma4:31b", "OLLAMA_API_KEY")]
    if [(m["provider"], m["model"], m["credential_env"]) for m in config["models"]] != expected:
        raise ValueError("Exactly the prospectively selected models and credential routes required")
    if any(config[k] is not False for k in ("pilot_budget_approved", "pilot_start_authorized", "main_start_authorized", "methods_frozen", "ir6_approval_transferred")):
        raise ValueError("This proposal never grants generation/spending authority")
    if (config["output_token_limit_including_reasoning"] != 4096
            or config["pilot_total_generation_attempts"] != 18 or config["pilot_generation_attempts_per_model"] != 6
            or config["transport_retries"] != 0 or config["repair_generations"] != 0
            or config["provider_json_schema_constrained_decoding"] is not False):
        raise ValueError("Pilot scope, output bound, retry or decoding policy differs")


def metadata_messages(question: str, context: dict[str, Any]) -> list[dict[str, str]]:
    if set(context) != {"catalog", "resources"}:
        raise ValueError("Only a model-visible resource bundle is allowed")
    return [{"role": "system", "content": interpretation_prompt()},
            {"role": "user", "content": canonical({"question": question, "resource_bundle": context})}]


def boolean_messages(context: dict[str, Any], instruction: str) -> list[dict[str, str]]:
    if set(context) != {"question", "state"}:
        raise ValueError("Only model-visible question and state are allowed")
    return [{"role": "system", "content": instruction}, {"role": "user", "content": canonical(context)}]


def payload(model: dict[str, Any], messages: list[dict[str, str]], output_limit: int = 4096) -> dict[str, Any]:
    if type(output_limit) is not int or not 1 <= output_limit <= 4096:
        raise ValueError("Fixed output bound required")
    if [m["role"] for m in messages] != ["system", "user"]:
        raise ValueError("Exactly one system and user message, no hidden conversation")
    if len(canonical(messages).encode()) > 131072:
        raise ValueError("Common message byte limit exceeded; do not truncate")
    if model["provider"] == "openai":
        return {"model": model["model"], "input": deepcopy(messages), "max_output_tokens": output_limit,
                "reasoning": {"effort": model["reasoning_effort"]}, "store": False, "service_tier": "default"}
    if model["provider"] == "gemini":
        return {"systemInstruction": {"parts": [{"text": messages[0]["content"]}]},
                "contents": [{"role": "user", "parts": [{"text": messages[1]["content"]}]}],
                "generationConfig": {"maxOutputTokens": output_limit, "temperature": model["temperature"],
                    "thinkingConfig": {"thinkingLevel": model["thinking_level"].upper()}}}
    if model["provider"] == "ollama_cloud":
        return {"model": model["model"], "messages": deepcopy(messages), "stream": False,
                "think": model["think"], "options": {"temperature": model["temperature"], "num_predict": output_limit}}
    raise ValueError("Only the three selected routes are in scope")


def count_payload(model: dict[str, Any], messages: list[dict[str, str]]) -> dict[str, Any]:
    request = payload(model, messages)
    if model["provider"] == "openai":
        return {"model": model["model"], "input": request["input"]}
    if model["provider"] == "gemini":
        # Includes the complete system instruction; do not send it as an invalid top-level field.
        return {"generateContentRequest": {"model": "models/" + model["model"], **request}}
    raise ValueError("No assumed free/pre-generation Ollama token-count route")


def pilot_quote(config: dict[str, Any]) -> dict[str, Any]:
    if config["pilot_total_generation_attempts"] != 18 or config["pilot_generation_attempts_per_model"] != 6:
        raise ValueError("The prospective six-per-model pilot bound must not expand")
    multiplier = Decimal(config["price_safety_multiplier"]) * Decimal(config["tax_fee_planning_multiplier"]) * Decimal(config["eur_per_usd_planning_assumption"])
    rows = []
    for model in config["models"]:
        rates = [Decimal(model[k]) for k in ("input_usd_per_million", "output_usd_per_million")]
        if any(not rate.is_finite() or rate <= 0 for rate in rates):
            raise ValueError("Finite positive planning prices required")
        usd = (Decimal(model["input_reservation_bound"]) * rates[0] + Decimal(config["output_token_limit_including_reasoning"]) * rates[1]) * 6 / 1_000_000
        rows.append({"provider": model["provider"], "model": model["model"], "maximum_attempts": 6,
                     "input_reservation_bound": model["input_reservation_bound"], "maximum_list_price_usd": str(usd),
                     "maximum_accounted_eur_under_assumptions": str(usd * multiplier),
                     "twofold_price_reservation_usd": str(usd * Decimal(config["price_safety_multiplier"]))})
    return {"schema_version": "ir7-pilot-quote-1", "rows": rows, "maximum_generation_attempts": 18,
            "maximum_accounted_eur_under_assumptions": str(sum(Decimal(r["maximum_accounted_eur_under_assumptions"]) for r in rows)),
            "proposed_ceiling_eur": config["proposed_pilot_ceiling_eur"],
            "proposed_ollama_reservation_stop_usd": config["proposed_pilot_ollama_reservation_stop_usd"],
            "full_campaign_authorized": False, "pilot_authorized": False,
            "not_a_prediction_or_provider_billing_guarantee": True,
            "all_generation_probes_count_toward_18": True, "ir6_authority_transferred": False}


def pilot_items() -> list[dict[str, Any]]:
    """New constructed nonclinical development inputs, never copied main observations.

    The common pilot set is pinned before new answers and excluded from main
    analyses. Its content correctness cannot select models or gate main entry.
    """
    uri = "sdc://devices/ir7-development-control/state"
    base: dict[str, Any] = {"catalog": [{"uri": uri, "name": "state", "description": "Constructed development observation."}],
            "resources": [{"uri": uri, "payload": {"uri": uri, "data": {"raw": {
                "device_id": "ir7-development-control", "display_name": "Development Control",
                "metrics": [{"handle": "dev.observation", "code": "synthetic-item-count", "coding_system": "urn:example:development",
                             "value": 17, "unit": "1", "timestamp": "2026-11-23T00:00:01Z"}]},
                "semantic_enrichment": {"metrics": [{"handle": "dev.observation", "semantic_name": "item_count",
                                                    "label": "item count", "value": 17, "unit": "1"}]}}}}]}
    generic = deepcopy(base)
    generic["resources"][0]["payload"]["data"].pop("semantic_enrichment")
    large = deepcopy(base)
    large["resources"][0]["payload"]["data"]["raw"]["development_padding"] = [{"sample_index": i, "category": "constructed_no_patient_data", "observed_count": i % 23}
                                                                                for i in range(850)]
    question = 'Report the observed item count from "Development Control".'
    items = [{"item": "P01", "purpose": "small FULL JSON/transport", "messages": metadata_messages(question, base)},
             {"item": "P02", "purpose": "GENERIC JSON/transport", "messages": metadata_messages(question, generic)},
             {"item": "P03", "purpose": "large constructed context, no main source", "messages": metadata_messages(question, large)}]
    from sdc_mcp_gateway.revision.ir7_preparation import BOOLEAN_CONDITIONS, boolean_prompt
    for ordinal, (condition, presence) in enumerate(zip(BOOLEAN_CONDITIONS, (True, False, True), strict=True), 4):
        context = {"question": 'Is alarm "development-alarm" active at the declared evaluation time?',
                   "state": {"uri": uri, "data": {"evaluation_time": "2026-11-23T00:00:01Z", "raw": {
                       "device_id": "ir7-development-control", "alarms": [{"handle": "development-alarm", "presence": presence}]}}}}
        items.append({"item": f"P{ordinal:02d}", "purpose": "Boolean format / " + condition,
                      "messages": boolean_messages(context, boolean_prompt(condition))})
    return [{**row, "messages_sha256": digest(row["messages"]), "excluded_from_main": True,
             "constructed_not_native_sdc_capture": True, "content_success_is_not_a_gate": True} for row in items]
