# Core Layer

`production.py` owns the only production control flow. Core stages consume
immutable, fingerprinted artifacts in one direction:

```text
ProductFamilyV3 -> CopyV1 -> DownloadManifestV2 -> FinalSourceIntentV2
-> VisualDesignKitV21 -> ImageTaskV13 -> ImagePromptV2 -> bounded paid response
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
- `visual_design_kit`: the single child visual-plan owner, using the locally classified originals.
- `planning_contract`: work-wire v3 schemas and shared proposal/local-execution/confirmation capabilities; supplied field/ID catalogs and atomic field updates. Kit V20 content identity is unchanged.
- `planning_identity`: role-content-v2 dependencies include explicit source corrections, effective brand/policy design context, separate repair context and stable grant scope. Historical output reuse requires matching current source semantics and an exact saved candidate; matching image bytes alone is insufficient.
- `planning_journal`: per-request submission accounting, atomic pending-action admission and explicit saved-proposal adoption for the existing planner, never a scheduler. Diagnostics use the admission scope predicate. Complete SHA-bound response evidence, not error prose, settles received/rejected outcomes; sent calls remain charged.
- `planning_feedback` / `planning_provenance`: self-contained work transport, per-role sealed evidence and response recovery; no second controller or semantic judge.
- `final_source_intents`: local gallery, pixels and literal text from PaddleOCR-VL-1.6 classify source roles; `review_required` retains an image with an inconclusive purpose.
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

`factory.py planning-status --job <job> [--child <asin>]` is a read-only projection
of current contract issues, evidence-catalog identities and exact
pending request IDs. It writes no locks, artifacts or grants. `resolve-planning-response`
recovers local saved evidence only; it is not a provider-side request-status query.
Unknown outcomes without verifiable response bytes remain unresolved.

`run --stages brief --planning-tasks <json>` accepts exact
`{child, role, visual_design_kit_id}` selections from `planning-status`. It is a
repair execution subset, not a new RunScope. Shared facts, sources,
brand/design inputs must still match the saved child contract; otherwise it
stops before dispatch rather than expanding the selection. Unselected role
statements, journal state and shared receipts are preserved.

Candidate inventory is a read-only presence projection, not currentness or public eligibility.
The production summary reports independent asset/binding/request/quality counts;
never sum them into a generated-image total. An existing candidate with no current
binding blocks automatic initial generation; explicit revision is a separate action.
Delivery consumes the candidate owner's immutable provenance references and the
native-receipt owner, not a hand-built candidate DTO. Exports use
`Fianl_pics/<parent>/<child>/<role>.<ext>` and immutable child URL snapshots.
Submit-ready canonical workbooks are projected to `Final_templates/<parent>/`.
Same-hash commits are idempotent; different content is never overwritten or
silently renamed. Canonical job artifacts remain the only execution authorities.

`restore-role-contract --job <job> --input <request.json>` previews an explicit
saved acceptance for a currently pending role. The request fixes child/role,
expected kit ID, compiled snapshot and candidate manifest path/SHA, and the exact
original consumed origin indexed in that child's journal. No directory-wide
search, schema migration, rehashed acceptance, request settlement or publishing approval
is performed. Applying requires `--apply --proposal-sha256 <preview hash>
--decision-id <id> --reason <reason>`. Current facts, source corrections, bytes,
shared design and actual edit request must still match; changes affecting other
roles or an active role operation stop the transaction.

The journal retains replaced ready origins in its existing design_history.
Local restoration is prepared before the canonical kit changes and completed
last; unfinished decisions fence normal image execution. Retry the SAME input,
preview hash and decision ID to finish locally. `cancel-role-restoration` requires
the exact current plan artifact SHA and a reason; it restores only the prepared
transaction's preimage and does not cancel any remote request or reset spending.
Planning status exposes these local decisions and the current plan artifact SHA.
Task/prompt projection remains with its existing owners in a separately requested
brief stage. Restoring a contract never upgrades human publishing evidence.

Role-scoped hard-policy revisions narrow only `role_specific_rules` and
`role_visual_direction` by main/scene/func/size family. Shared/unknown constraints
remain global. Shared art is checked against its sealed initial context; execution
also checks the consumed role origin's actual frozen scope, so updating a row
context cannot launder an old acceptance. ImageTask policy/context identities use
the same role projection. A role-only change keeps shared art and requires that
role's original planner to `confirm_policy` (accept, patch or block); it does not
repurchase a full initial plan or silently change other roles.

Tool requests carry only their selected role policies plus all shared constraints.
Stop/retry work retains the initial shared plan's stable epoch and advances only
the affected role's rules; other-role edits cannot reopen no-progress work.
Existing unknown reservations, counters, source/quantity/material/correction gates
and actual-request candidate matching remain in force. Planning status exposes
`accepted_role_policy_current` independently of the saved brief's status.

`configure-measurement-source --job <job> --input <json>` previews a scoped
`authorize` or `revoke` job-input decision; apply requires the preview hash,
unique decision ID and reason. Authorization names child, exact size role,
existing source_id and declared structured fact fields. Original planning receipts retain their separate disposition. Current raw attributes, fact status,
source image bytes and scope must match. Positive scalar lengths and explicitly
labelled dimension tuples bind their whole raw field/value, axis and unit. Ambiguous
bounds/part conditions are rejected, not stripped and printed as exact values.
The Apify source owner supplies one canonical raw directory; raw_dir metadata is
not a runtime path selector or fallback search list.

`statement:` IDs remain separate from image measurement IDs. The original planner
selects one source kind for a size contract; its output is still an original-photo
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
