from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import sys
from tempfile import TemporaryFile
from typing import Any, TextIO, cast

import anyio
from pydantic import AnyUrl

from sdc_mcp_gateway.sdc.streaming_provider import EPR


async def probe(config: Path, root: Path, command: Any) -> dict[str, Any]:
    """Real stdio MCP client/server; no language model or preassembled answer context."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sdc_mcp_gateway.main", "serve", "--config", str(config),
              "--mie", str(root / "config/informatics-ir2/mapping.json")],
        cwd=str(root),
    )
    device = EPR.removeprefix("urn:uuid:")
    uri = f"sdc://devices/{device}/state"
    with TemporaryFile(mode="w+", encoding="utf-8") as error_log:
        async with stdio_client(parameters, errlog=cast(TextIO, error_log)) as streams:
            async with ClientSession(
                streams[0], streams[1], read_timeout_seconds=timedelta(seconds=15),
            ) as session:
                initialized = await session.initialize()

                async def read() -> dict[str, Any]:
                    response = await session.read_resource(AnyUrl(uri))
                    text = getattr(response.contents[0], "text")
                    result: dict[str, Any] = json.loads(text)
                    return cast(dict[str, Any], result["data"])

                async def await_value(expected: int | None = None) -> dict[str, Any]:
                    with anyio.fail_after(25):
                        while True:
                            data = await read()
                            metrics = data["metrics"]
                            if metrics and data["provider_status"] == "connected":
                                row = next(m for m in metrics if m["handle"] == "m.0")
                                if expected is None or float(row["value"]) == expected:
                                    return data
                            await anyio.sleep(0.05)

                before = await await_value()
                await anyio.to_thread.run_sync(lambda: command("metric", value=93))
                after = await await_value(93)
                resources = await session.list_resources()
                tools = await session.list_tools()
                history = await session.read_resource(AnyUrl(f"sdc://devices/{device}/history"))
                history_data = json.loads(getattr(history.contents[0], "text"))["data"]
                return {
                    "protocol_version": initialized.protocolVersion,
                    "resource_count": len(resources.resources), "tool_count": len(tools.tools),
                    "before": before, "after": after, "history_entries": len(history_data),
                    "passed": after["update_sequence"] > before["update_sequence"]
                    and not tools.tools and len(resources.resources) == 10,
                }

