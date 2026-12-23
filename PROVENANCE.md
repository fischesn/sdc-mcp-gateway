# Profile provenance and third-party notices

The project license applies to original project materials. This software distribution
does not include Java dependencies, model weights, provider credentials or study transcripts.

- The three profiles in src/sdc_mcp_gateway/sdc/mdib_profiles are project test
  fixtures (original Git commit 934ae4f). Both the monitor and heterogeneous profiles
  contain corrected demonstration codes. These files are not vendor product specifications.
- config/informatics-ir2/profiles contains eight synthetic variants and one negative
  fixture, not nine independently developed devices. config/informatics-ir3/stream-monitor.xml
  is the synthetic streaming template. Its installed copy under sdc/fixtures is identical.
  These study fixtures are distinct from the external profiles used for transfer analysis;
  none of the latter is distributed here.
- config/informatics-ir5/reference-mdib.xml is adapted from SDCri 7.0.0,
  [glue-examples/src/main/resources/provider1/mdib.xml](https://gitlab.com/sdc-suite/sdc-ri/-/blob/cc46b3b8e113c80ef4977920160b858ac72f1343/glue-examples/src/main/resources/provider1/mdib.xml).
  Copyright (c) 2019 SDCri. See LICENSES/SDCri-MIT.txt, LICENSES/SDCri-NOTICE.txt
  and LICENSES/SDCri-BSD-3-Clause.txt for the project license and upstream notices.
  The additional upstream notice is preserved for context; the Java runtime and
  JAXB implementation are not included. The patient identifier and name fields are
  upstream example placeholders, not observations of patients.
  For numeric.ch1.vmd0, the overlay sets Type to 147842 in its IEEE namespace and
  Unit to /min in UCUM. The protocol stack is not modified.
  Original SHA-256: 9c3c68df38982e79f25d0c00cfe841b805b88846fbdd443b28a549fa1883b9ad.
  Overlay SHA-256: b9a2fe627ff670ef1ceef86e3a9416903b664b34092ea7e08f4829efca5fc2a3.

The included rubric preserves scoring rules, not approval messages or personal rater
assignments. Model settings describe evaluated configurations; they confer no access
or authorization. The private pilot approval workflow is not part of this distribution.
Static simulator passphrases protect temporary test keys only; they are not deployment
credentials. External dependencies retain their respective licenses. See LICENSE for
the gateway's MIT terms.
