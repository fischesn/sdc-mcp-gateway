from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import logging
from pathlib import Path
import sys
from threading import Barrier, Thread
import time
from typing import Any
import uuid

from sdc_mcp_gateway.sdc.semantic_profiles import load_profile_mdib

PASSWORD = "ir3-reference"
EPR = "urn:uuid:5dc11073-0000-4000-8000-000000000703"


def run_provider(mdib_path: Path, tls_dir: Path, *, epr: str = EPR) -> None:
    from sdc11073.certloader import mk_ssl_contexts_from_folder
    from sdc11073 import loghelper
    from sdc11073.httpserver.httpserverimpl import _ThreadingHTTPServer
    from sdc11073.provider import SdcProvider
    from sdc11073.wsdiscovery import WSDiscovery
    from sdc11073.xml_types.dpws_types import ThisDeviceType, ThisModelType

    class ReusableServer(_ThreadingHTTPServer):
        allow_reuse_address = True

    class HttpsListener:
        """Pinned-SDK test harness, not a patch to the installed protocol stack."""
        def __init__(self, port: int, ssl: Any) -> None:
            self.httpd = ReusableServer(loghelper.get_logger_adapter("ir3-listener"), ("127.0.0.1", port),
                                        0, ["gzip", "deflate"])
            self.httpd.socket = ssl.server_context.wrap_socket(self.httpd.socket, server_side=True)
            self.my_port = self.httpd.server_port
            self.dispatcher = self.httpd.dispatcher
            self.thread = Thread(target=self.httpd.serve_forever, daemon=True)
            self.thread.start()

        def stop(self) -> None:
            self.httpd.shutdown()
            self.httpd.server_close()  # type: ignore[no-untyped-call]
            self.thread.join(5)

    ssl = mk_ssl_contexts_from_folder(tls_dir, ssl_passwd=PASSWORD)
    port = 0
    provider: Any = None
    listener: Any = None
    mdib: Any = None

    def start(discovery: Any) -> dict[str, Any]:
        nonlocal provider, listener, mdib, port
        mdib = load_profile_mdib(mdib_path)
        mdib.sequence_id = uuid.uuid4().urn
        with mdib.metric_state_transaction(set_determination_time=False) as transaction:
            for descriptor in mdib.descriptions.objects:
                if "NumericMetricDescriptor" in type(descriptor).__name__:
                    state = transaction.get_state(descriptor.Handle)
                    state.MetricValue.DeterminationTime = time.time()
        listener = HttpsListener(port, ssl)
        port = listener.my_port
        provider = SdcProvider(
            discovery, ThisModelType(manufacturer="Synthetic IR3 reference", model_name="IR3 monitor"),
            ThisDeviceType(friendly_name="Synthetic IR3 monitor"), mdib, epr,
            ssl_context_container=ssl,
        )
        provider.start_all(start_rtsample_loop=False, shared_http_server=listener)
        provider.publish()
        return {"x_addrs": provider.get_xaddrs(), "sequence_id": mdib.sequence_id,
                "mdib_version": mdib.mdib_version, "epr": epr}

    def stop() -> None:
        nonlocal provider, listener
        if provider is not None:
            provider.stop_all()
            provider = None
        if listener is not None:
            listener.stop()
            listener = None

    def change_metric(request: dict[str, Any]) -> None:
        with mdib.metric_state_transaction(set_determination_time=False) as transaction:
            state = transaction.get_state(request.get("handle", "m.0"))
            state.MetricValue.Value = Decimal(str(request["value"]))
            state.MetricValue.DeterminationTime = time.time() + request.get("time_offset_s", 0)

    def change_alert(request: dict[str, Any]) -> None:
        with mdib.alert_state_transaction() as transaction:
            state = transaction.get_state("ac0.mds0")
            state.Presence = bool(request["presence"])

    with WSDiscovery("127.0.0.1") as discovery:
        print(json.dumps({"event": "ready", **start(discovery)}), flush=True)
        try:
            for line in sys.stdin:
                request = json.loads(line)
                kind = request["kind"]
                try:
                    if kind == "stop":
                        break
                    if kind == "offline":
                        stop()
                    elif kind == "restart":
                        details = start(discovery)
                        print(json.dumps({"event": "reply", "id": request["id"], **details}), flush=True)
                        continue
                    elif kind == "metric":
                        change_metric(request)
                    elif kind == "alert":
                        change_alert(request)
                    elif kind == "concurrent":
                        barrier = Barrier(2)

                        def metric_task() -> None:
                            barrier.wait(timeout=5)
                            change_metric(request)

                        def alert_task() -> None:
                            barrier.wait(timeout=5)
                            change_alert(request)

                        # Competing requests, but distinct SDC transactions/reports, not joint atomicity.
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            jobs = [pool.submit(metric_task), pool.submit(alert_task)]
                            for job in jobs:
                                job.result(timeout=10)
                    elif kind == "context":
                        with mdib.context_state_transaction() as transaction:
                            transaction.disassociate_all("PC.mds0")
                            transaction.mk_context_state("PC.mds0", request["patient"], set_associated=True)
                    else:
                        raise ValueError("Unknown provider-control command")
                    print(json.dumps({"event": "reply", "id": request["id"],
                                      "command": kind,
                                      "sequence_id": mdib.sequence_id,
                                      "mdib_version": mdib.mdib_version}), flush=True)
                except Exception as exc:
                    print(json.dumps({"event": "error", "id": request["id"],
                                      "error": str(exc)}), flush=True)
        finally:
            stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="IR3 synthetic streaming provider controller")
    parser.add_argument("--mdib", type=Path, required=True)
    parser.add_argument("--tls-dir", type=Path, required=True)
    parser.add_argument("--epr", default=EPR)
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    run_provider(args.mdib, args.tls_dir, epr=args.epr)


if __name__ == "__main__":
    main()

