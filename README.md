# SDC-to-MCP Gateway — offline study software

Research prototype for synthetic data, not a medical device or an agent control interface.
This snapshot is a curated software subset, not a release of study data or a full experiment runner.
Release candidate 2.0.0-rc2 (Python 2.0.0rc2). See CITATION.cff, PROVENANCE.md and PROFILE-SHA256.csv.
The release ZIP includes SHA256SUMS.txt for its payload. The earlier evaluation data are separate.
See tested-versions.txt for the Windows test environment; wheels are not included.

## Fresh installation

Use an empty Python 3.14 virtual environment from this directory. The offline checks do not require API
keys, a device, Java, or network access. Remove any API credentials from the environment. With a local
wheel directory containing the dependencies listed in pyproject.toml and test/build tools, run:

    python -m pip install --no-index --find-links WHEEL_DIR setuptools wheel pytest hypothesis
    python -m pip install --no-index --find-links WHEEL_DIR --no-build-isolation ".[mcp,sdc]"
    python -m pip check
    python -I -m pytest -q -p no:cacheprovider -o pythonpath=
    python -I examples/offline_read.py

Replace WHEEL_DIR with the local path. Dependency distributions are not bundled. For a source-tree
comparison omit the pytest option "-o pythonpath=". Run from the checkout root to resolve test fixtures.
The example uses a synthetic report and an in-memory MCP client. Check the two readings (72 then 81),
history, zero exported device tools and the deterministic answer without a model call.
This does not test multicast discovery, a network subscription, model services or device hardware.

## Where to look

Under src/sdc_mcp_gateway: sdc/streaming.py and state_store.py handle reports and bounded history;
mcp/streaming_resources.py projects the resource view. See config/gateway.streaming.example.yaml.
Inspect mapping/ and docs/sdc-mie.md for rule resolution; sdc/extractor.py handles source extraction.
The small config/sdc_mie.yaml demo is distinct from the evaluation table in config/informatics-ir2.
agent_eval/deterministic_baseline.py and deterministic_workflow.py implement deterministic comparisons;
agent_eval/grounding.py checks references. The revision modules and scripts/rr3b_agent/protocol.py
support offline protocol inspection. config/study-models.json distinguishes model aliases and hosts;
it is not a runtime credentials file. Access to hosted versions and exact model replay are not guaranteed.

Only the tested offline paths are intended here. Other research modules may require additional
fixtures, simulators or study inputs not included here. Do not start network providers or connect
this prototype to real devices. No campaign authorizations, private ratings, raw results or external
provider binaries are included. See LICENSE for the project license; dependencies retain their own terms.
