from sdc_mcp_gateway.sdc.extractor import MdibSnapshotExtractor
from sdc_mcp_gateway.sdc.stream_normalizer import normalize_states


class SetMetricStateOperationStateContainer:
    DescriptorHandle = "set_metric_0"
    DescriptorVersion = StateVersion = 0


def test_operation_state_is_not_a_measurement() -> None:
    operation = SetMetricStateOperationStateContainer()
    mdib = type("Mdib", (), {"states": [operation], "descriptions": []})()
    snapshot = MdibSnapshotExtractor().extract(mdib, provider_epr="urn:uuid:rr1b")
    assert not snapshot.metrics
    assert snapshot.raw_mdib["unsupported_state_types"] == {type(operation).__name__: 1}
    assert not normalize_states([operation], {})
