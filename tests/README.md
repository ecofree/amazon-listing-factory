# Test Suites

`scripts/run_production_tests.py` is the canonical production admission suite.
It lists representative contracts for the currently reachable production chain.
Large targeted regression files may contain additional current-chain tests, but
they are not release gates unless explicitly selected by that script.

Do not use `python -m unittest discover -s tests` as a release gate. Retired
runtime behavior and its tests must be physically deleted, not hidden behind
suite filters or moved to a legacy test area.

## Permanent Budget

- Up to 100 current production tests and 60 seconds locally. The runner prints the active count.
- test_visual_flow_contract covers one subject image per child, style reuse under local changes, the original response, independent candidate recovery, scoped measurements and source corrections.
- test_image_branch_v1 covers local classification, late evidence, source roles and isolation.
- `image_boundary_fixture.py` retains native image and transport, external background,
  instance projection and paid-receipt disposition contracts. `convergence_fixture.py`
  retains explicit resend grants and cross-process gateway admission. Synthetic
  fixtures do not prove actual generated-image quality.
- `publication_resize_fixture.py` folds model-first enlargement, explicit GPU command/
  identity checks, failure-without-fallback, confirmed-artifact local derivation,
  immutable parent/receipt binding, interrupted commit recovery, idempotence and
  unresolved-paid-request protection into the existing generation-state case.
  Global-Lanczos assertions were removed. Unit GPU execution is stubbed, never real inference.
- `generation_selection_fixture.py` covers selection preflight through the real
  controller/state writer, read-only dry runs, explicit scope expansion, invocation
  versus full completion, unknown receipts and cached candidate reuse. Local copy
  output is synthetic and is not image-model quality evidence.
- Delivery and source fixtures exercise verified facts, provider receipts and recovery. Generation selection retains the current scope and source boundaries.
- `four_category_fixture.py` folds primary-product routing, real listing-row/field-plan
  size labels, explicit dimension axes/units, and advice-versus-hard-policy checks
  into existing cases. Exact observation reuse shares the classify-to-prompt case;
  changed-source evidence still forces observation. Delivery tests consume real
  CandidateManifest/receipt producers instead of enriching mocked candidates.
  They cover no-clobber export races, canonical family paths and URL snapshots;
  scoped planning checks preserve unselected statements and journal entries.
- statement_measurement_fixture checks original evidence, preview, authorization, role binding and revocation. Source identity and eligibility are separate from rendered image quality.
- `recovery_contract_fixture.py` extends existing recovery/source cases: old
  staging is explicitly reprojected, not accepted by a compatibility reader;
  independent candidates require current planning acceptance and explicit source
  mapping; received native results finalize locally with original receipt/body
  retained. Crash continuation/idempotence and observation ownership preserve
  unknown outcomes and original attempts. No real jobs or model services run.
- `unit_work_fixture.py` merges full-goal partial fetch, scoped copy, useful-child
  ordering, required-before-additional confirmation, concurrent request registration
  and reuse of locally saved candidates into existing cases. The cache continuation
  exercises the real controller and stage owners; source/model content, pixels and prior
  URL verification are synthetic. Missing business facts must still block the workbook.
  `continuity_flow_fixture.py` preserves sibling task/prompt identities across scoped builds;
  publish contracts preserve unselected sibling URLs. None establishes live image quality.
- Run targeted tests while editing and the production suite once at completion.
- Do not run historical/full discovery without explicit user instruction.
- Add only the smallest test reproducing a reachable production failure; merge
  or delete overlapping coverage in the same area.
- Do not add SP-API tests before SP-API is active in production.
