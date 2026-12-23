from __future__ import annotations

import argparse
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import sys
from threading import Event, Thread
import time
from typing import Any
import uuid

from sdc_mcp_gateway.sdc.semantic_profiles import load_profile_mdib


def run(config: dict[str, Any]) -> None:
    from sdc11073.certloader import mk_ssl_contexts_from_folder
    from sdc11073.provider import SdcProvider
    from sdc11073.wsdiscovery import WSDiscovery
    from sdc11073.xml_types.dpws_types import ThisDeviceType, ThisModelType
    from sdc11073.xml_types.pm_types import AlertSignalPresence

    ssl = mk_ssl_contexts_from_folder(Path(config["tls"]), ssl_passwd=config["password"])
    providers, mdibs = [], []
    stop = Event()
    errors: list[str] = []
    def updates(mdib: Any) -> None:
        counter = 0
        while not stop.wait(config["interval_s"]):
            counter += 1
            try:
                for handle, value in (
                    ("numeric.ch1.vmd0", Decimal(counter)),
                    ("string2.ch0.vmd1", "UPPERCASE" if counter % 2 else "lowercase"),
                    ("enumstring2.ch0.vmd0", None),
                ):
                    with mdib.metric_state_transaction(set_determination_time=False) as transaction:
                        state = transaction.get_state(handle)
                        if state.MetricValue is None:
                            state.mk_metric_value()
                        if value is None:
                            allowed = mdib.descriptions.handle.get_one(handle).AllowedValue
                            value = allowed[counter % len(allowed)].Value
                        state.MetricValue.Value = value
                        state.MetricValue.DeterminationTime = time.time()
                with mdib.alert_state_transaction() as transaction:
                    condition = transaction.get_state("ac0.mds0")
                    condition.Presence = bool(counter % 2)
                    signal = transaction.get_state("as0.mds0")
                    signal.Presence = AlertSignalPresence.ON if counter % 2 else AlertSignalPresence.OFF
            except Exception as exc:
                errors.append(str(exc))
                break

    with WSDiscovery("127.0.0.1") as discovery:
        try:
            for epr in config["eprs"]:
                mdib = load_profile_mdib(Path(config["mdib"]))
                mdib.sequence_id = uuid.uuid4().urn
                provider = SdcProvider(
                    discovery, ThisModelType(manufacturer="Synthetic IR5 reference", model_name="IR5 workload"),
                    ThisDeviceType(friendly_name="Synthetic IR5 provider"), mdib, epr,
                    ssl_context_container=ssl,
                )
                provider.start_all(start_rtsample_loop=False)
                provider.publish()  # type: ignore[no-untyped-call]
                providers.append(provider)
                mdibs.append(mdib)
            threads = [Thread(target=updates, args=(mdib,), daemon=True) for mdib in mdibs]
            for thread in threads:
                thread.start()
            print(json.dumps({"event": "ready", "providers": {
                epr: provider.get_xaddrs() for epr, provider in zip(config["eprs"], providers, strict=True)
            }, "nonce": uuid.uuid4().hex, "pid": os.getpid()}), flush=True)
            sys.stdin.readline()
            stop.set()
            for thread in threads:
                thread.join(10)
            print(json.dumps({"event": "stopped", "errors": errors}), flush=True)
        finally:
            stop.set()
            for provider in providers:
                provider.stop_all()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    logging.basicConfig(level=logging.CRITICAL)
    run(json.loads(args.config.read_text("utf-8")))

