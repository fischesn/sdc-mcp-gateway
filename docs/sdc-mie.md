# SDC-MIE research mapping formats

SDC-MIE is a versioned research representation for projecting SDC observations
into MCP resources. It is not an IEEE standard, a TogoMCP file format, a clinical
ontology validation, or a device certification.

## Qualified format 1.1

The new [IR2 configuration](../config/informatics-ir2/mapping.json) uses
[schema 1.1](../src/sdc_mcp_gateway/mapping/schemas/sdc-mie-1.1.schema.json).
Code identity is the tuple of coding system, explicitly supplied version, and
code. A handle binding additionally requires the configured provider identity
and profile; an unqualified handle is never a fallback. Operator-configured
profiles are not inferred from untrusted device descriptions.

A present but unknown or contradictory code cannot be overridden by a familiar
handle. A missing code can resolve through an explicit scoped binding. A code
with a different namespace or version does not silently match.

Units have their own coding-system identity. A missing source unit or unit
namespace is unsupported, not completed from the mapping. Incompatible units
are conflicting. Explicit representation aliases can be declared, but the
mapper neither converts numeric values nor replaces source units. Absence of a
conversion rule is not evidence of unit compatibility.

| State | Meaning | Consumer expectation |
|---|---|---|
| mapped | Qualified identity or configured scoped handle and an accepted explicit unit representation | Use declared semantics with source/version context |
| unmapped | No declared qualified match | Retain raw facts; do not guess a clinical label |
| unsupported | Extraction is unsupported, or required source-unit information is absent | Treat the element as insufficient for semantic interpretation |
| conflicting | Scoped identity evidence contradicts supplied coding, or units disagree | Expose the conflict and refrain from confident interpretation |

Unsupported extraction takes priority over lookup. Only mapped elements receive
semantic labels. Original code, namespaces, version fields, handle, value, unit,
timestamp, validity and freshness remain visible. Device/provider scope is
retained; alarm Source references are extracted rather than guessed from names.
A recognized concept with stale data is still a mapping result, not proof that
the value is fresh or clinically usable.

### Decision procedure (qualified metric observations only)

First validate the schema and cross-entry constraints. Reject the entire
configuration for a duplicate code key or scope key, **even for identical
targets**. Index both keys to the same rule objects. An absent version is
a literal part of the key, not a wildcard. There is no first-match tie break.

```text
if extraction unsupported: return unsupported
C = lookup(system, version, code) if code is present else none
H = lookup(provider, profile, handle) if both scopes are present else none
if H exists and code is present and C is not H: return conflicting
R = C if code is present else H
if R is none: return unmapped
if unit or unit system is absent: return unsupported
if (unit system, unit version, unit) not in {R.unit_key} union R.alias_keys:
    return conflicting
return mapped(R, basis = qualified_code if C exists else scoped_handle)
```

In particular, an unknown code with a matching scope contradicts the rule;
an unknown code without a matching scope stays unmapped. A consistent double
match counts once. The result always includes source fields and a reason;
only the final branch adds a semantic label. Alarm references use the source
relationships, not this metric lookup.

## Simulator format 1.0: correction notice

The [demo mapping](../config/sdc_mie.yaml) is now artifact 1.0.1. The schema
and archived experiment outputs are unchanged. Schema 1.0 is an unqualified research
table, not a validated MDC interpretation. Its old global-handle configuration
is still loadable, but the current mapper does not use unscoped handles as
fallbacks. Its results identify their basis as legacy_code. The current mapper
also applies unsupported precedence and refuses to impute missing source units.

The nomenclature audit found incorrect legacy labels: published MDC lists
identify 150456 as oxygen saturation and 150452 as plethysmogram, whereas the old
1.0.0 table used those values for heart rate and oxygen saturation. The corrected
demo uses 147842 for ECG heart rate and 150456 for oxygen saturation. It has no
scalar mapping for 150452 (MDC_PLETH). See the [HL7 MDC expansion](https://hl7.org/fhir/uv/phd/en/ValueSet-MDCnotObject.html).
The demo's beats/min is a simulator string, not an added alias in the qualified table.

Use code table, simulator, tasks, dummy consumer and example MDIBs from one
version. To reproduce the earlier serialized-context scores, use the
[original software package](https://doi.org/10.5281/zenodo.22960634), not
the current examples. Those scores measure agreement with the task contract,
not correct interpretation of standard codes. Never regenerate a frozen lock
against corrected files. The qualified journal table did not require a change.

## Validation and provenance

Both formats are checked with JSON Schema Draft 2020-12 and cross-entry model
validation. Format 1.1 rejects duplicate qualified codings, duplicate scoped
bindings, unscoped handles, missing namespaces and ambiguous unit aliases.
Bounds and access metadata remain declarations, not permission to execute.

Exact configuration SHA-256 values accompany resource payloads and evidence.
See the [profile inventory](../PROVENANCE.md) and [offline semantic tests](../tests/test_ir2_semantics.py).
The [study companion](https://doi.org/10.5281/zenodo.24722761) is a separate version, not bundled here.

## Relationship to other metadata approaches

Explicit semantic context and schema-guided tool use are established ideas.
SDC-MIE specializes them to declared SDC source identities and observed state;
it neither reuses TogoMCP serialization nor establishes a new general standard.
Any utility for agents must be tested independently of mapping coverage.
