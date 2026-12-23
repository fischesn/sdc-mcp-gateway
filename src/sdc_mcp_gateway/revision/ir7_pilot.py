from typing import Any

def format_check(item: str, text: str) -> dict[str, Any]:
    from sdc_mcp_gateway.agent_eval.multistep import FinalAnswer, _strict_json
    try:
        data = _strict_json(text)
        if item in {"P04", "P05", "P06"}:
            valid = isinstance(data, dict) and set(data) == {"active_alarm"} and type(data["active_alarm"]) is bool
        else:
            FinalAnswer.model_validate(data)
            valid = True
    except (ValueError, TypeError):
        valid = False
    return {"answer_schema_conformant": valid, "task_content_correctness": None,
            "format_or_content_is_an_entry_gate": False}
