from __future__ import annotations

from contextvars import ContextVar
import functools
import gzip
import json
from pathlib import Path
from queue import Queue
import threading
import time
from typing import Any
from unittest.mock import patch

CURRENT: ContextVar[dict[str, Any] | None] = ContextVar("ir5-current-resource", default=None)


class EventLog:
    def __init__(self, path: Path):
        self.path = path
        self.queue: Queue[dict[str, Any] | None] = Queue()
        self.error: str | None = None
        self.thread = threading.Thread(target=self._write, daemon=True)
        self.thread.start()

    def emit(self, row: dict[str, Any]) -> None:
        self.queue.put(row)

    def _write(self) -> None:
        try:
            with gzip.open(self.path, "wt", encoding="utf-8") as output:
                while (row := self.queue.get()) is not None:
                    output.write(json.dumps(row, separators=(",", ":")) + "\n")
        except Exception as exc:
            self.error = str(exc)

    def close(self) -> None:
        self.queue.put(None)
        self.thread.join(30)
        if self.thread.is_alive() or self.error:
            raise RuntimeError("Measurement log failed: " + str(self.error))


class Instrumentation:
    """Opt-in, process-local wrappers; original algorithms and SDK files are unchanged."""
    def __init__(self, log: EventLog):
        self.log = log
        self.patches: list[Any] = []
        self.counter = 0
        self.lock = threading.Lock()
        self.samples: set[tuple[str, str]] = set()

    def wrap(self, owner: Any, attribute: str, stage: str, mode: str = "ordinary") -> None:
        original = getattr(owner, attribute)
        @functools.wraps(original)
        def measured(*args: Any, **kwargs: Any) -> Any:
            record: Any = None
            token: Any = None
            if mode == "resource":
                with self.lock:
                    self.counter += 1
                    request_id = self.counter
                record = {"event": "resource_read", "request_id": request_id,
                          "uri": str(args[1]), "t0_ns": time.perf_counter_ns(), "stages_ns": {}}
                token = CURRENT.set(record)
            start = time.perf_counter_ns()
            error = None
            try:
                result = original(*args, **kwargs)
                if mode == "resource":
                    payload = getattr(result, "data", {})
                    record["device"] = payload.get("device_id") if isinstance(payload, dict) else None
                return result
            except Exception as exc:
                error = type(exc).__name__
                if mode == "resource":
                    self.log.emit(record | {"t1_ns": time.perf_counter_ns(), "error": error})
                    CURRENT.reset(token)
                raise
            finally:
                end = time.perf_counter_ns()
                active = CURRENT.get()
                if mode != "resource" and active is not None:
                    active["stages_ns"][stage] = active["stages_ns"].get(stage, 0) + end - start
                elif mode == "ordinary":
                    endpoint = getattr(args[0], "_device_location", None) if args else None
                    self.log.emit({"event": "span", "stage": stage, "t0_ns": start, "t1_ns": end,
                                   "endpoint": endpoint, "thread": threading.get_ident(), "error": error,
                                   "tls_server_side": getattr(args[0], "server_side", None) if args else None})
                if mode == "serialization" and active is not None:
                    active["t1_ns"], active["error"] = end, error
                    self.log.emit(active)
                    CURRENT.set(None)
        handle = patch.object(owner, attribute, measured)
        handle.start()
        self.patches.append(handle)

    def install(self) -> None:
        import ssl
        from sdc11073.consumer.consumerimpl import SdcConsumer
        from sdc11073.pysoap.soapclient import SoapClient
        from sdc11073.pysoap.msgreader import MessageReader
        from sdc_mcp_gateway.sdc import streaming, stream_normalizer
        from sdc_mcp_gateway.sdc.state_store import VersionedStateStore
        from sdc_mcp_gateway.mapping.mapper import SdcMieMapper
        from sdc_mcp_gateway.mcp.streaming_resources import StreamingResourceRegistry
        from sdc_mcp_gateway.mcp.resources import ResourceRegistry
        from sdc_mcp_gateway.models import ResourcePayload
        from sdc_mcp_gateway.mcp import server
        for owner, attr, stage in [
            (ssl.SSLSocket, "do_handshake", "tls_handshake"),
            (SdcConsumer, "_connect", "sdc_tcp_tls_connect"),
            (SdcConsumer, "_get_metadata", "sdc_host_metadata"),
            (SdcConsumer, "_mk_hosted_services", "sdc_hosted_metadata"),
            (SdcConsumer, "do_subscribe", "sdc_subscribe"),
            (SdcConsumer, "start_all", "sdc_start_all"),
            (SoapClient, "post_message_to", "soap_post_including_transport"),
            (SoapClient, "get_from_url", "soap_http_get"),
            (MessageReader, "read_received_message", "soap_xml_envelope_parse_validate"),
            (MessageReader, "read_get_mdib_response", "soap_mdib_deserialize"),
            (streaming.StreamingSdcConsumer, "_resolve", "directed_endpoint_resolution"),
            (streaming.StreamingSdcConsumer, "_read_snapshot", "full_read_normalize_install"),
            (streaming, "normalize_states", "normalize_full"),
            (stream_normalizer, "normalize_states", "normalize_report"),
            (streaming, "frame_from_message", "decode_report_including_normalize"),
            (VersionedStateStore, "apply", "cache_apply"),
            (VersionedStateStore, "install", "cache_install"),
            (streaming.StreamingSdcConsumer, "get_snapshots", "cache_view"),
            (ResourceRegistry, "__init__", "registry_construction"),
            (SdcMieMapper, "map_device_metrics", "mapping"),
            (ResourcePayload, "model_dump", "pydantic_payload_dump"),
        ]:
            self.wrap(owner, attr, stage)
        self.wrap(StreamingResourceRegistry, "read", "resource", mode="resource")
        self.wrap(server, "_json", "json_serialization", mode="serialization")

    def trace(self, row: dict[str, Any]) -> None:
        event = row["event"]
        frame = row.get("frame", {})
        provider = row.get("provider", frame.get("provider", ""))
        item: dict[str, Any] = {"event": event, "provider": provider, "t_ns": time.perf_counter_ns()}
        for key in ("kind", "generation", "wire_sha256", "received_at", "received_mono", "mode", "error"):
            if key in row:
                item[key] = row[key]
        if frame:
            item["frame"] = {k: v for k, v in frame.items() if k != "entities"}
            item["entities"] = [{k: e[k] for k in ("kind", "handle", "state_version", "source_time")}
                                for e in frame.get("entities", [])]
        if event == "wire_report":
            sample_key = (provider, str(row["kind"]))
            with self.lock:
                first = sample_key not in self.samples
                self.samples.add(sample_key)
            if first:
                item["sample_soap_xml"] = row["soap_xml"]
        if "outcome" in row:
            item["outcome"] = row["outcome"]
        self.log.emit(item)

    def close(self) -> None:
        for handle in reversed(self.patches):
            handle.stop()

