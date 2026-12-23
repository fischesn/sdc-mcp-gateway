from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, model_validator


class GatewaySection(BaseModel):
    name: str = "sdc-to-mcp-gateway"
    mode: str = "read-only"
    log_file: str = "data/logs/gateway.jsonl"
    expose_raw_mdib: bool = True
    allow_tools: bool = False
    allow_write_operations: bool = False

    @model_validator(mode="after")
    def enforce_no_execution_configuration(self) -> "GatewaySection":
        if self.allow_write_operations:
            raise ValueError(
                "Fail-closed no-execution boundary: allow_write_operations must remain false"
            )
        if self.mode not in {"read-only", "dry-run-tools"}:
            raise ValueError("gateway.mode must be 'read-only' or 'dry-run-tools'")
        if self.allow_tools != (self.mode == "dry-run-tools"):
            raise ValueError(
                "gateway.allow_tools must be true exactly when gateway.mode is 'dry-run-tools'"
            )
        return self


class SdcSection(BaseModel):
    adapter: str = "dummy"
    discovery_timeout_s: int = 5
    provider_whitelist: list[str] = Field(default_factory=list)
    local_ip: str = "127.0.0.1"
    max_devices: int | None = None
    simulation_config: str | None = None
    simulation_elapsed_s: float = 0.0
    tls_dir: str | None = None
    provider_profiles: dict[str, str] = Field(default_factory=dict)
    provider_endpoints: dict[str, list[str]] = Field(default_factory=dict)
    stale_after_s: float = Field(default=5, gt=0)
    resync_interval_s: float = Field(default=30, gt=0)
    reconnect_delay_s: float = Field(default=1, gt=0)
    history_limit: int = Field(default=128, ge=1)
    history_window_s: float = Field(default=300, gt=0)


class McpSection(BaseModel):
    server_name: str = "sdc-mcp-gateway"
    transport: str = "stdio"


class GatewayConfig(BaseModel):
    gateway: GatewaySection = Field(default_factory=GatewaySection)
    sdc: SdcSection = Field(default_factory=SdcSection)
    mcp: McpSection = Field(default_factory=McpSection)

    @model_validator(mode="after")
    def validate_streaming_scope(self) -> GatewayConfig:
        if self.sdc.adapter == "sdc11073-stream":
            if self.gateway.allow_tools:
                raise ValueError("Streaming MCP tools remain disabled; review receipts are host-local only")
            if not self.sdc.provider_whitelist or self.sdc.tls_dir is None:
                raise ValueError("Streaming requires explicit provider_whitelist and tls_dir")
            if set(self.sdc.provider_endpoints) - set(self.sdc.provider_whitelist):
                raise ValueError("Directed endpoints must belong to an allowed provider")
        return self

    @classmethod
    def from_file(cls, path: str | Path) -> "GatewayConfig":
        data = _load_yaml(path)
        return cls.model_validate(data)


def _load_yaml(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected a YAML mapping at {path}")
    return loaded
