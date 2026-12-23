"""Read-only stdio MCP server for an archived, source-derived IR6 session view."""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, cast

from sdc_mcp_gateway.agent_eval.frozen_resources import FrozenObservation, FrozenResourceRegistry
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.mcp.server import create_mcp_server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--observation", required=True, type=Path)
    parser.add_argument("--mapping", required=True, type=Path)
    parser.add_argument("--arm", required=True, choices=("GENERIC", "FULL"))
    args = parser.parse_args()
    observation = FrozenObservation(args.observation.read_text("utf-8"))
    registry = FrozenResourceRegistry(observation, load_mapping(args.mapping), args.arm)
    server = create_mcp_server(cast(Any, registry), server_name="sdc-mcp-ir6-frozen")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
