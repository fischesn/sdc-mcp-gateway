"""Run from the project root. Local SDK sessions, synthetic reports, no network or LLM."""
from datetime import timedelta
import json

import anyio
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import AnyUrl

from sdc_mcp_gateway.agent_eval.deterministic_baseline import run_deterministic
from sdc_mcp_gateway.agent_eval.frozen_resources import FrozenObservation, FrozenResourceRegistry
from sdc_mcp_gateway.mcp.server import create_mcp_server
from sdc_mcp_gateway.mcp.streaming_resources import StreamingResourceRegistry
from sdc_mcp_gateway.revision.review_fixture import DEVICE, PROVIDER, ReviewFixture
from sdc_mcp_gateway.revision.streaming_review_evidence import AUTH
from sdc_mcp_gateway.sdc.state_store import iso
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer


async def run():
    fixture = ReviewFixture(scope="dependencies")
    start = iso(fixture.clock.wall)
    # No worker or discovery is started. Supply normalized reports to the real store.
    consumer = StreamingSdcConsumer({PROVIDER: "monitor"}, ssl_context_container=object())
    consumer.store = fixture.store
    registry = StreamingResourceRegistry(consumer, fixture.mapping)
    server = create_mcp_server(registry)
    timeout = timedelta(seconds=10)
    async with create_connected_server_and_client_session(
        server, read_timeout_seconds=timeout
    ) as client:
        async def read(section):
            uri = AnyUrl(f"sdc://devices/{DEVICE}/{section}")
            reply = await client.read_resource(uri)
            return json.loads(reply.contents[0].text)["data"]

        before = await read("state")
        tools = await client.list_tools()
        fixture.workflow.propose("review", fixture.request, proposer="tester")
        fixture.clock.tick(0.1)
        fixture.update("m0", value=81, timestamp=iso(fixture.clock.wall))
        after = await read("state")
        history = await read("history")
        decision = fixture.workflow.decide("review", action="approve", authorization=AUTH)

    # D_NL consumes the study's frozen view, not the live registry's response format.
    end = iso(fixture.clock.wall)
    obs = FrozenObservation.capture(
        consumer.get_snapshots(), {DEVICE: history},
        captured_at=end, evaluation_time=end, window_start=start,
    )
    registry.close()
    frozen = FrozenResourceRegistry(obs, fixture.mapping, "GENERIC")
    async with create_connected_server_and_client_session(
        create_mcp_server(frozen), read_timeout_seconds=timeout
    ) as client:
        trace = await run_deterministic(client, f'What is the heart rate on device "{DEVICE}"?')

    def heart_rate(state):
        return next(m["value"] for m in state["metrics"] if m["semantic_name"] == "heart_rate")

    result = {
        "values": [heart_rate(before), heart_rate(after)],
        "history_entries": len(history),
        "tools": len(tools.tools),
        "review": decision["proposal"]["state"],
        "model_calls": trace["model_calls"],
        "answer": trace["final_answer"]["status"],
    }
    if result != {"values": [72, 81], "history_entries": 2, "tools": 0, "review": "expired",
                  "model_calls": 0, "answer": "answer"} or not any(
        c["value"] == 81 and c["uri"].endswith("/state") for c in trace["final_answer"]["claims"]
    ):
        raise RuntimeError(f"Unexpected offline evidence: {result}")
    print(json.dumps(result))


if __name__ == "__main__":
    anyio.run(run)
