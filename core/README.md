# Core Layer

`production.py` owns the only production control flow. Core stages consume
immutable, fingerprinted artifacts in one direction:

```text
ProductFamilyV3 -> CopyV1 -> DownloadManifestV2 -> FinalSourceIntentV2
-> VisualDesignKitV22 -> ImageTaskV13 -> ImagePromptV2 -> bounded paid response
-> native integrity -> CandidateManifestV9 -> local image delivery -> ReleaseManifestV7 -> publish -> template
```

Category-specific facts and role rules live in `products/<category>` and its
manifest. Core code must not branch on category names or preserve obsolete
schemas, cache readers, controllers, or fallbacks.

Each stage has one authority:

- `source_fetch` and `schema`: strict ProductFamilyV3 input and raw Apify evidence.
- `copy_polish`: exact source-copy grouping and CopyV1 provenance.
- `asset_manager`: validated, job-relative DownloadManifestV2.
- `final_source_intents`: final per-source intent plus child-level size arbitration; main uses the reliable observed appearance reference, not a fixed source index.
- `required_role_policy`: required image roles used by every downstream gate.
- visual_design_kit creates one visual direction per child from one classified subject image. A changed local topic reuses that direction when the actual style request is unchanged.
- planning_identity and planning_journal retain the child scope, billed submissions, recovery evidence and explicit retry decisions.
- image_task_inputs assigns original images and projects facts for each local purpose. The image provider chooses copy and composition during generation.
- `visual_semantics`: product fact identity and shared visual-planner transport traces.
- `measurement_sources`: the sole measurement-source authority, moved out of image_task_inputs. Default observed-image quantities remain unchanged; explicit child/size-role permissions may select verified scalar or explicitly axis-labelled product attributes as text-only statements or declared schematic diagrams. It never creates facts, image measurements, or publishing decisions.
- `image_tasks`: deterministic immutable reference-edit contracts, one per confirmed child/source role.
- `image_prompt_compiler`: brief-stage lossless projection of each task into immutable ImagePromptV2; generation never recompiles it.
- `image_generation`: one initial candidate; only an explicit human `revise` request creates another candidate. Owns one selector/read-only preflight for bounded debug execution, reused by the controller; no separate generation controller.
- `imagegen_artifacts`: shared native integrity and publication normalization before candidate commit.
- `image_upscale`: RealESRNet x4plus enlargement through NCNN on an explicitly bound GPU on an exclusive GPU slot. Lanczos enlargement is only for confirmed artifact recovery; execution failures are not visual-artifact verdicts.
- `candidate_state`: immutable candidate identity and commit/recovery, including confirmed upscale-artifact recovery from a finalized native receipt. It owns the shared candidate/prompt handoff used by generation and release. Model-request provenance is retained; a new output SHA never inherits an approval.
- `image_provider_transport`: bounded response/envelope/URL/base64 reads and size-bounded transport of the selected original image references.
- `image_response`: durable paid-image receipts; unknown replacement is disabled by default; operator grants are consumed atomically. Bound expired-URL results require explicit unavailable-result disposition; native bytes always take precedence.
- `service_response`: durable single-request storage for the existing fetch and copy owners, with atomic reservation and saved-result recovery; no transport scheduler or candidate/approval authority.
- `copy_measurements`: CopyWriter's structured-fact measurement checks (subject, axis, units and qualifiers), reusing text_evidence; no second fact source or model.
- `model_call_health`: shared transport-domain cooldown and cross-process half-open admission, separate from receipt authorization.
- `release_manifest`: deterministic eligibility from current candidates and source evidence.
- `publish`: approved-image upload only.
- `template_engine`: complete-family template generation only.

JobStateV8 records reason_code, next_action, resume_condition and accepted generation
execution scope. A limited call never silently becomes a full-scope resume; explicit
`--all-generation-tasks` acknowledges that change without authorizing receipt resends. Unknown remote outcomes require review. Saved-byte failures permit
local recovery only. Marking a stage complete never resolves an error. Old-state
jobs and old planning protocols are not silently migrated. The controller rejects retired
planning artifacts before starting image stages. Only deterministic product identity,
evidence-reference and structured fact checks remain in plan compilation; natural
language image-copy counts are not adjudicated by a second regex/LLM judge.

The planning-status command reports the child design, source identity and outstanding request IDs. Use resolve-planning-response for original evidence recovery or an explicit request disposition. Status inspection sends no requests.

Use the normal brief stage for that child. Local classification, style input and the source inventory determine the current work. Explicit image revision is independent of the original planning response.

`configure-measurement-source --job <job> --input <json>` previews a scoped
`authorize` or `revoke` job-input decision; apply requires the preview hash,
unique decision ID and reason. Authorization names child, exact size role,
existing source_id and declared structured fact fields. Original planning receipts retain their separate disposition. Current raw attributes, fact status,
source image bytes and scope must match. Positive scalar lengths and explicitly
labelled dimension tuples bind their whole raw field/value, axis and unit. Ambiguous
bounds/part conditions are rejected, not stripped and printed as exact values.
The Apify source owner supplies one canonical raw directory; raw_dir metadata is
not a runtime path selector or fallback search list.

Declared measurement IDs remain separate from image observations. Each size edit uses its own original. The default text_only mode uses standalone labels without arrows.
edit. Default `text_only` uses standalone declared labels without arrows.
Explicit `annotation_mode: declared_diagram` permits schematic arrows on visible
product extents, never calibrated measurements, hidden endpoints or pixel-derived
values. Optional per-field `labels` must match the bound quantity or its existing
approved US display conversion (e.g. an authorized inch label), not free copy.
Statement JSON is hashed evidence, never an image attachment.
The delivery package retains exact statement and source bindings for dimensions.
Revocation invalidates affected role, template and current delivery eligibility;
it never regenerates existing images or cancels remote unknowns.

Local recovery commands (all default to preview; apply requires proposal SHA,
decision ID and reason):
- `reproject-image-contracts`: regenerate task/prompt projections from current
  planning authority, never reinterpret retired staging permissions. Preserve
  role inventory and original byte backups; interrupted commits block execution
  and resume the same decision. Missing acceptance remains blocked.
- `adopt-saved-candidate`: explicitly adopt original paid bytes into an already
  accepted current contract, with a bijective same-child source-ID/SHA mapping.
  This is a new operator binding, not a claim that different prompts are equal.
  Original manifests/requests stay immutable; a current human decision is required for public publishing.
- `finalize-received-result`: prove the original independent transport binding,
  then locally normalize/commit its saved native bytes. Preserve the original
  receipt backup, HTTP envelope and native. Interrupted commits resume without
  POST or repeated committed enhancement; this does not create current approval.
