# Architecture

`core/production.py` is the only production controller. Full runs, resume and
`--stages` use the same handlers:

```mermaid
flowchart LR
  A["ProductFamilyV3"] --> B["CopyV1"]
  A --> C["DownloadManifestV2"]
  C --> D["Local classification and selective PaddleOCR"]
  D --> E["VisualDesignKitV21 per child"]
  E --> T["ImageTaskV13 and ImagePromptV2"]
  T --> G["Original receipt and native result"]
  G --> H["Candidate binding and local delivery"]
  H --> R["ReleaseManifestV7"]
  R --> P["Storage and public GET"]
  B --> X["Family workbook and package"]
  P --> X
```

## Ownership

- ProductFamily binds the requested ASIN, marketplace, extraction contract and source hashes.
  Use the child's title, then its legible original, then product attributes for the same named
  measurement. A variation name identifies a choice. It cannot prove a physical dimension.
- Local source evidence and classification own gallery purposes. OCR supplies text. Preserve
  legible measurements on mixed-use originals. Ask for additional reading only on the relevant
  source. Reconcile a pending request under its existing ID.
- The child planner chooses staging, action, layout and evidence. Category policies describe
  product structure and the permitted main image. Function placement and scene composition
  have separate fields. Dimensions stay attached to the measured part and operating state.
- Compile printable text from approved bindings. The task consumes its exact text, source
  identifiers and positions. Reference crops belong to a specific original. Deliver a valid
  generated image directly. Human comparisons belong to frozen tests.
- The original receipt determines whether a slot can proceed. An explicit rejection may move to
  another eligible route. A single transport call cannot repeat the POST on its own. An unknown
  outcome requires reconciliation or an applicable, unused authorization. Keep the raw response
  and finalize locally whenever possible. GET recovery remains independent of generation.
- A code rebind requires an idle, paused workspace and changes only its source revision.
  It never changes business selections, resumes an old order or rewrites payment evidence.
- The template and the image branch consume the same effective facts. Required published images
  and verified URLs determine listing eligibility. Optional gaps stay visible. The package
  binds adopted candidates, original prompts, sources, workbook and delivery files.
- Use a separate workspace for image tests. Specify the two children per family in
  `batch freeze`, then dispatch only the returned IDs with `--first-pass`. Report missing
  slots, actual source coverage, visible quality, supplements and execution completion independently.

## Canonical artifacts

```text
job_state.json
source/product_family_v3.json
reports/run_scope_v5.json
reports/copy_v1.json
images/download_manifest_v2.json
reports/final_source_intents_v2.jsonl
reports/visual_design_kits_v21.jsonl
reports/visual_design_kit_traces/<child>/attempt_budget.json
reports/image_tasks_v13.jsonl
reports/image_prompts_v2.jsonl
reports/release_manifest_v7.json
reports/production_summary_v3.json
images/_r2_image_urls.csv
delivery/current.json
```

The planning journal filename is retained for receipt identity. The order's immutable artifacts
stay with its owner. A template draft can contain unresolved fields. Public storage, a finished
workbook, a locally committed package and successful Amazon submission are distinct outcomes.

## Execution selection and outcomes

`--generation-tasks` is a generate-only debug permission, never a smaller output
inventory or planning workaround. It validates before state changes. `None` means
omitted; explicit empty lists fail. Selected dry-run validates actual tasks/prompts
without candidate/receipt recovery. Returning from accepted selected execution to
all-current-scope execution requires `--all-generation-tasks`. Ordinary jobs need
no extra flag. Invocation results and whole-job completion remain separate.
