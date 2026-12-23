from __future__ import annotations

from collections.abc import Callable
import hashlib
from queue import Empty, Full, Queue
from threading import Event, Thread
import time
from typing import Any
from urllib.parse import urlparse

from sdc_mcp_gateway.models import DeviceSnapshot
from sdc_mcp_gateway.sdc.consumer import Sdc11073Consumer, SdcConsumer
from sdc_mcp_gateway.sdc.state_store import ReportFrame, VersionedStateStore
from sdc_mcp_gateway.sdc.stream_normalizer import frame_from_message, frame_record, normalize_states


class StreamingSdcConsumer(SdcConsumer):
    """Long-lived observation-only subscriptions; resource reads never perform network I/O."""

    def __init__(
        self, providers: dict[str, str | None], *, local_ip: str = "127.0.0.1",
        endpoints: dict[str, list[str]] | None = None, ssl_context_container: Any = None,
        stale_after_s: float = 5, resync_interval_s: float = 30,
        reconnect_delay_s: float = 1, queue_limit: int = 256,
        history_limit: int = 128, history_window_s: float = 300,
        trace: Callable[[dict[str, Any]], None] | None = None,
        delivery: Callable[[ReportFrame], list[ReportFrame]] | None = None,
        socket_timeout_s: int = 2,
    ) -> None:
        if not providers or ssl_context_container is None:
            raise ValueError("Streaming requires explicit providers and TLS contexts")
        if resync_interval_s <= 0 or reconnect_delay_s <= 0 or queue_limit < 1:
            raise ValueError("Positive streaming limits required")
        self.providers = dict(providers)
        self.endpoints = dict(endpoints or {})
        if set(self.endpoints) - set(providers):
            raise ValueError("Directed endpoint must belong to an explicit provider")
        for addresses in self.endpoints.values():
            if not addresses or any(urlparse(a).scheme != "https" for a in addresses):
                raise ValueError("Streaming directed endpoints must use HTTPS")
        self.local_ip, self.ssl_contexts = local_ip, ssl_context_container
        self.resync_interval, self.reconnect_delay = resync_interval_s, reconnect_delay_s
        self.queue_limit, self.socket_timeout = queue_limit, socket_timeout_s
        self.trace, self.delivery = trace, delivery
        self.store = VersionedStateStore(
            providers, stale_after_s=stale_after_s, history_limit=history_limit,
            history_window_s=history_window_s,
        )
        self._stop = Event()
        self._threads: list[Thread] = []

    def discover(self) -> list[str]:
        return list(self.providers)

    def get_snapshots(self) -> list[DeviceSnapshot]:
        return self.store.snapshots()

    def start(self) -> None:
        if self._stop.is_set():
            raise RuntimeError("Closed streaming consumer cannot be restarted")
        if self._threads:
            return
        for provider in self.providers:
            thread = Thread(target=self._run, args=(provider,), daemon=True,
                            name="sdc-observation-" + str(len(self._threads)))
            self._threads.append(thread)
            thread.start()

    def close(self) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=max(8, self.socket_timeout * 4))
        if any(t.is_alive() for t in self._threads):
            raise RuntimeError("Streaming worker did not terminate within close timeout")

    def _emit(self, value: dict[str, Any]) -> None:
        if self.trace is not None:
            self.trace(value)

    def _resolve(self, provider: str) -> Any:
        from sdc11073.definitions_sdc import SdcV1Definitions
        from sdc11073.wsdiscovery import Service

        if provider in self.endpoints:
            self._emit({"event": "endpoint", "provider": provider, "mode": "explicit_directed_https"})
            return Service(types=list(SdcV1Definitions.MedicalDeviceTypesFilter), scopes=None,
                           x_addrs=self.endpoints[provider], epr=provider, instance_id="1")
        adapter = Sdc11073Consumer(provider_whitelist=[provider], local_ip=self.local_ip,
                                  discovery_timeout_s=1)
        for service in adapter._discover_services():
            if service.epr == provider:
                self._emit({"event": "endpoint", "provider": provider, "mode": "ws_discovery"})
                return service
        raise ConnectionError("Configured provider not discovered")

    def _read_snapshot(self, client: Any, provider: str, generation: int) -> dict[str, Any]:
        for _ in range(3):
            response = client.client("Get").get_mdib()
            context_xml = None
            descriptors, states = response.result
            version = response.mdib_version_group
            if any("ContextDescriptor" in type(d).__name__ for d in descriptors) and not any(
                "ContextState" in type(s).__name__ and hasattr(s, "Handle") for s in states
            ):
                context = client.client("Context").get_context_states()
                cv = context.mdib_version_group
                if (cv.sequence_id, cv.instance_id, cv.mdib_version) != (
                    version.sequence_id, version.instance_id, version.mdib_version
                ):
                    continue
                states = list(states) + list(context.result.ContextState)
                context_xml = context.p_msg.raw_data.decode("utf-8")
            by_handle = {str(d.Handle): d for d in descriptors}
            frame = ReportFrame(
                provider, generation, str(version.sequence_id), version.instance_id,
                int(version.mdib_version), "snapshot", normalize_states(list(states), by_handle),
                time.time(), time.monotonic(), hashlib.sha256(response.p_msg.raw_data).hexdigest(),
            )
            if not self.store.install(
                frame, {h: int(d.DescriptorVersion or 0) for h, d in by_handle.items()},
            ):
                raise RuntimeError("Full snapshot rejected by version/epoch guard")
            self._emit({
                "event": "snapshot", "frame": frame_record(frame),
                "descriptors": {h: int(d.DescriptorVersion or 0) for h, d in by_handle.items()},
                "soap_xml": response.p_msg.raw_data.decode("utf-8"),
                "additional_context_soap_xml": context_xml,
            })
            return by_handle
        raise RuntimeError("Could not obtain matching MDIB/context snapshot versions")

    def _run(self, provider: str) -> None:
        from sdc11073 import observableproperties as properties
        from sdc11073.consumer.consumerimpl import SdcConsumer as SdkConsumer
        from sdc11073.definitions_sdc import SdcV1Definitions
        from sdc11073.xml_types.actions import Actions

        allowed = {Actions.EpisodicMetricReport, Actions.EpisodicAlertReport,
                   Actions.EpisodicContextReport, Actions.DescriptionModificationReport}
        while not self._stop.is_set():
            client: Any = None
            session_closed = Event()
            generation = self.store.begin_session(provider)
            queue: Queue[tuple[str, Any, float, float, str]] = Queue(self.queue_limit)
            overflow = Event()
            callbacks: dict[str, Any] = {}
            try:
                service = self._resolve(provider)
                if not service.x_addrs or urlparse(service.x_addrs[0]).scheme != "https":
                    raise ConnectionError("Provider did not advertise HTTPS")
                client = SdkConsumer(
                    service.x_addrs[0], SdcV1Definitions, self.ssl_contexts,
                    socket_timeout=self.socket_timeout, force_ssl_connect=True,
                )

                def handler(kind: str) -> Callable[[Any], None]:
                    def receive(
                        message: Any, _closed: Event = session_closed,
                        _generation: int = generation,
                        _queue: Queue[tuple[str, Any, float, float, str]] = queue,
                        _overflow: Event = overflow,
                    ) -> None:
                        if _closed.is_set():
                            return
                        received_at, received_mono = time.time(), time.monotonic()
                        wire = message.p_msg.raw_data
                        wire_hash = hashlib.sha256(wire).hexdigest()
                        self._emit({
                            "event": "wire_report", "provider": provider, "generation": _generation,
                            "kind": kind, "received_at": received_at, "received_mono": received_mono,
                            "wire_sha256": wire_hash, "soap_xml": wire.decode("utf-8"),
                        })
                        try:
                            _queue.put_nowait((kind, message, received_at, received_mono, wire_hash))
                        except Full:
                            _overflow.set()
                            self.store.invalidate(provider, "report_queue_overflow")
                    return receive

                for kind, observable in {
                    "metric": "episodic_metric_report", "alert": "episodic_alert_report",
                    "context": "episodic_context_report",
                    "description": "description_modification_report",
                }.items():
                    callbacks[observable] = handler(kind)
                properties.strongbind(client, **callbacks)  # type: ignore[no-untyped-call]
                client.start_all(not_subscribed_actions=set(Actions) - allowed,
                                 fixed_renew_interval=2)
                if not client.is_connected:
                    raise ConnectionError("Required offered subscriptions did not establish")
                self._emit({"event": "subscribed", "provider": provider, "generation": generation,
                            "allowed_actions": sorted(str(a) for a in allowed),
                            "subscription_status": dict(client.subscription_status)})
                descriptors = self._read_snapshot(client, provider, generation)
                last_refresh = time.monotonic()
                while not self._stop.is_set():
                    if not client.is_connected:
                        raise ConnectionError("Subscription health lost")
                    if overflow.is_set() or time.monotonic() - last_refresh >= self.resync_interval:
                        descriptors = self._read_snapshot(client, provider, generation)
                        last_refresh = time.monotonic()
                        overflow.clear()
                    try:
                        kind, message, wall, mono, wire_hash = queue.get(timeout=0.1)
                    except Empty:
                        continue
                    if kind == "description":
                        self.store.invalidate(provider, "description_change_requires_snapshot")
                        descriptors = self._read_snapshot(client, provider, generation)
                        last_refresh = time.monotonic()
                        continue
                    frame = frame_from_message(client, message, provider, generation, kind,
                                               descriptors, wall, mono, wire_hash)
                    delivered = self.delivery(frame) if self.delivery is not None else [frame]
                    needs_refresh = False
                    for item in delivered:
                        outcome = self.store.apply(item)
                        self._emit({"event": "delivery", "frame": frame_record(item), "outcome": outcome,
                                    "applied_at": time.time(), "applied_mono": time.monotonic(),
                                    "injection_layer": "gateway_after_validated_soap"
                                    if self.delivery else None})
                        needs_refresh |= outcome["requires_snapshot"]
                    if needs_refresh:
                        descriptors = self._read_snapshot(client, provider, generation)
                        last_refresh = time.monotonic()
            except Exception as exc:
                self.store.invalidate(provider, "connection_or_processing_error", disconnected=True)
                self._emit({"event": "disconnected", "provider": provider,
                            "generation": generation, "error": str(exc)})
            finally:
                session_closed.set()
                if client is not None:
                    try:
                        if callbacks:
                            properties.unbind(client, **callbacks)  # type: ignore[no-untyped-call]
                    except Exception:
                        pass
                    try:
                        client.stop_all()
                    except Exception:
                        pass
            if not self._stop.is_set():
                self._stop.wait(self.reconnect_delay)
        self.store.invalidate(provider, "consumer_closed", disconnected=True)


def streaming_consumer_from_config(config: Any) -> StreamingSdcConsumer:
    """Keep optional protocol/TLS dependencies behind the SDC adapter boundary."""
    from pathlib import Path
    try:
        from sdc11073.certloader import mk_ssl_contexts_from_folder
    except ImportError as exc:
        from sdc_mcp_gateway.sdc.consumer import MissingSdc11073Dependency
        raise MissingSdc11073Dependency("Install the optional sdc dependency for streaming") from exc

    return StreamingSdcConsumer(
        {p: config.provider_profiles.get(p) for p in config.provider_whitelist},
        local_ip=config.local_ip, endpoints=config.provider_endpoints,
        ssl_context_container=mk_ssl_contexts_from_folder(Path(config.tls_dir or "")),
        stale_after_s=config.stale_after_s, resync_interval_s=config.resync_interval_s,
        reconnect_delay_s=config.reconnect_delay_s, history_limit=config.history_limit,
        history_window_s=config.history_window_s,
    )

