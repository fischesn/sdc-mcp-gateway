from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import time
import uuid
from typing import Any
from threading import Lock, Thread

from sdc_mcp_gateway.experiments.perf_instrumentation import EventLog, Instrumentation
from sdc_mcp_gateway.mapping.mie_loader import load_mapping
from sdc_mcp_gateway.mcp.server import create_mcp_server
from sdc_mcp_gateway.mcp.streaming_resources import StreamingResourceRegistry
from sdc_mcp_gateway.sdc.streaming import StreamingSdcConsumer


def run(config: dict[str, Any]) -> None:
    from sdc11073.certloader import mk_ssl_contexts_from_folder

    output = Path(config["output"])
    metadata = {"pid": os.getpid(), "nonce": uuid.uuid4().hex, "boot_ns": time.perf_counter_ns()}
    (output / "gateway-process.json").write_text(json.dumps(metadata), encoding="utf-8")
    log = EventLog(output / "gateway-events.jsonl.gz")
    instrument = Instrumentation(log)
    cache = None
    finalized = False
    finalize_lock = Lock()

    def finalize() -> None:
        nonlocal finalized
        with finalize_lock:
            if finalized:
                return
            if cache is not None:
                cache.close()
                log.emit({"event": "final_store_statistics", "t_ns": time.perf_counter_ns(),
                          "providers": {p: cache.store.statistics(p) for p in config["endpoints"]}})
            instrument.close()
            log.close()
            finalized = True
            (output / "gateway-finalized.json").write_text(
                json.dumps({"finalized_ns": time.perf_counter_ns()}), encoding="utf-8",
            )

    def wait_for_finalize() -> None:
        while not finalized:
            if (output / "gateway-finalize-request.json").exists():
                finalize()
                return
            time.sleep(.1)
    try:
        instrument.install()
        cache = StreamingSdcConsumer(
            {epr: "ir3-java-one-concept" for epr in config["endpoints"]},
            endpoints=config["endpoints"],
            ssl_context_container=mk_ssl_contexts_from_folder(Path(config["tls"])),
            stale_after_s=5, resync_interval_s=30, reconnect_delay_s=1, socket_timeout_s=10,
            trace=instrument.trace,
        )
        cache.start()
        deadline = time.monotonic() + config["startup_timeout_s"]
        while not all(cache.store.statistics(p)["connected"] for p in config["endpoints"]):
            if time.monotonic() >= deadline:
                raise TimeoutError("Not all configured providers connected")
            time.sleep(.1)
        before = time.perf_counter_ns()
        registry = StreamingResourceRegistry(cache, load_mapping(config["mapping"]))
        server = create_mcp_server(registry, server_name="IR5 single-gateway measurement")
        metadata.update(ready_ns=time.perf_counter_ns(), resource_generation_ns=time.perf_counter_ns() - before,
                        resources=len(registry.list_resource_descriptors()))
        (output / "gateway-process.json").write_text(json.dumps(metadata), encoding="utf-8")
        Thread(target=wait_for_finalize, daemon=True).start()
        server.run(transport="stdio")
    finally:
        finalize()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    run(json.loads(args.config.read_text("utf-8")))

