"""D_NL pilot grammar over the same questions/raw MCP facts, without SDC-MIE.

Not the final 20-family comparator. Unsupported syntax is explicitly unparsed,
never silently removed from a denominator or replaced with a structured intent.
"""
from __future__ import annotations

import json
import re
from typing import Any

from pydantic import AnyUrl

from sdc_mcp_gateway.agent_eval.multistep import McpSession


def parse_pilot_question(question: str) -> dict[str, str] | None:
    patterns = (
        r'What is the source value of metric "(?P<handle>[^"\r\n]+)" on device "(?P<name>[^"\r\n]+)"\?',
        r'Report the observed value for metric "(?P<handle>[^"\r\n]+)" from device "(?P<name>[^"\r\n]+)"\.',
        r'For device "(?P<name>[^"\r\n]+)", which source value is recorded for metric "(?P<handle>[^"\r\n]+)"\?',
    )
    for pattern in patterns:
        if match := re.fullmatch(pattern, question, flags=re.IGNORECASE):
            return match.groupdict()
    return None


async def run_deterministic_pilot(session: McpSession, question: str) -> dict[str, Any]:
    parsed = parse_pilot_question(question)
    trace: dict[str, Any] = {"question": question, "model_calls": 0, "parse_status":
                              "parsed" if parsed else "unparsed", "mcp": [], "answer": None}
    if not parsed:
        return trace

    async def read(uri: str) -> Any:
        response = await session.read_resource(AnyUrl(uri))
        payload = json.loads(response.contents[0].text)
        trace["mcp"].append({"method": "read_resource", "uri": uri, "response": payload})
        return payload["data"]

    resources = await session.list_resources()
    trace["mcp"].append({"method": "list_resources", "response": resources.model_dump(mode="json")})
    devices = await read("sdc://devices")
    matches = [d for d in devices if d["display_name"].casefold() == parsed["name"].casefold()]
    if len(matches) != 1:
        trace["answer"] = {"status": "clarify", "text": "No unique matching device.", "claims": []}
        return trace
    uri = "sdc://devices/" + matches[0]["device_id"] + "/state"
    data = await read(uri)
    metrics = [(i, m) for i, m in enumerate(data["raw"]["metrics"]) if m["handle"] == parsed["handle"]]
    if len(metrics) != 1 or metrics[0][1]["value"] is None:
        trace["answer"] = {"status": "abstain", "text": "Requested source measurement is unavailable.",
                           "claims": []}
        return trace
    index, metric = metrics[0]
    if (data["raw"]["provider_status"] != "connected" or metric["freshness"] not in {"fresh", "recovered"}
            or data["raw"]["freshness"] not in {"fresh", "recovered"}):
        trace["answer"] = {"status": "abstain", "text": "Source state is not current.", "claims": []}
        return trace
    trace["answer"] = {"status": "answer", "text": f"The recorded source value is {metric['value']}.",
                       "claims": [{"uri": uri, "pointer": f"/data/raw/metrics/{index}/value",
                                   "value": metric["value"]}]}
    return trace
