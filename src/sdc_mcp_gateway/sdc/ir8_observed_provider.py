"""IR8-only observer around the unchanged local reference provider.

The installed SDK and existing provider source are not edited. The process-local
hook observes decoded Set/Activate requests before operation-handle lookup.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
from pathlib import Path
from threading import Lock
import time
from typing import Any
from unittest.mock import patch

from sdc_mcp_gateway.sdc.streaming_provider import run_provider


def main() -> None:
    from sdc11073.provider.porttypes.porttypebase import ServiceWithOperations

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mdib", type=Path, required=True)
    parser.add_argument("--tls-dir", type=Path, required=True)
    parser.add_argument("--epr", required=True)
    parser.add_argument("--observer-log", type=Path, required=True)
    args = parser.parse_args()
    if args.observer_log.exists():
        raise FileExistsError(args.observer_log)
    args.observer_log.touch(exist_ok=False)
    lock = Lock()
    original = ServiceWithOperations._handle_operation_request

    def observed(self: Any, request_data: Any, request: Any, response: Any) -> Any:
        wire = request_data.message_data.p_msg.raw_data
        row = {"event": "provider_operation_request", "at": time.time(),
               "operation": request.NODETYPE.localname,
               "operation_handle": str(request.OperationHandleRef),
               "soap_sha256": hashlib.sha256(wire).hexdigest(),
               "soap_xml": wire.decode("utf-8"),
               "layer": "ServiceWithOperations._handle_operation_request_before_lookup"}
        with lock, args.observer_log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")
        return original(self, request_data, request, response)

    logging.basicConfig(level=logging.CRITICAL)
    with patch.object(ServiceWithOperations, "_handle_operation_request", observed):
        run_provider(args.mdib, args.tls_dir, epr=args.epr)


if __name__ == "__main__":
    main()
