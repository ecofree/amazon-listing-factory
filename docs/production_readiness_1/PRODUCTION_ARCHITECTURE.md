# Production Readiness 1.0 — Current Architecture and Operating Contract

**Baseline branch:** `codex/model-native-image-refactor`
**Audited commit:** `504cc7c2368b149a45b50a4901a01ab4bc2d60ec`
**Current implementation:** uncommitted 2026-11-16 remediation; user requested no commits/push. Exact working-source hashes and validation are recorded in `docs/remediation_20261116/`. This document is the current contract, not a live acceptance result.

## 1. Product objective

The system accepts an explicitly authorized listing order (seed ASIN, seller/brand identity, marketplace, category, business facts, target family and spending policy), executes independent work that is ready, preserves successful artifacts, recovers only when safe, escalates decisions that require human authority, and delivers a verified listing package. A blocked order must not stop unrelated orders. An uncertain paid request must never be treated as unsent.

“Unattended” does not mean forcing every order to success. It means the system autonomously advances safe work, isolates failures, waits on external uncertainty, and asks a human only for decisions that require authority or unavailable evidence.

## 2. Baseline implementation and owners

The current repository already has one production stage controller and one batch dispatcher. Preserve these authorities; do not add parallel controllers.

| Responsibility | Existing authority |
|---|---|
| Order admission / initialization | `core/production_batch.py:create_batch`, `core/job.py` |
| Batch leases, order identity, spending admission, completion holds | `core/batch_ledger.py` |
| Stage execution, job lock, stage sequencing and run summary | `core/production.py:run_job` |
| Product identity and catalog facts | `ProductFamilyV3`, `core/product_family.py` |
| Frozen family/child scope | `RunScopeV5`, `core/run_scope.py` |
| Copy generation and copy artifact | `core/copy_polish.py`, `core/copy_writer.py`, `CopyV1` |
| Downloaded source bytes | `core/asset_manager.py`, `DownloadManifestV2` |
| Source role observations | `core/final_source_intents.py`, `FinalSourceIntentV2` |
| Child visual plan and planning operations | `core/visual_design_kit.py`, `Planning Journal`, `VisualDesignKitV20` |
| Image edit task and immutable prompt | `core/image_tasks.py`, `core/image_prompt_compiler.py` |
| Provider execution and native response | `core/image_generation.py`, `core/image_generation_executor.py`, `core/image_provider_*` |
| Candidate identity and pixels | `CandidateManifestV9`, `core/candidate_state.py` |
| Hard-fact QA and evidence | `core/image_qa.py`, `QAEvidenceV5` |
| Human visual/factual decisions | `HumanReviewV5` |
| Release eligibility | `core/release_manifest.py`, `ReleaseManifestV6` |
| Image publication and URL verification | `core/publish.py` |
| Amazon workbook plan and writing | `core/template_engine.py`, `core/template_*` |
| Immutable delivery package | `core/delivery_package.py` |
| Operator view and review actions | `core/batch_console.py`, `core/assets/batch_console.html` |

The artifact authorities above are not interchangeable. Job State records execution state; it does not prove candidate identity, QA approval, release eligibility, or delivery.

## 3. Target execution model

Keep `production.py` as the only stage controller and `production_batch.py` as the only persistent order dispatcher. The stage list remains the public maintenance interface. Internally, each owner exposes independently settleable work units and explicit dependency/currentness checks. Do not add a second DAG engine or duplicate artifact authority.

The target is dependency-aware progression across the existing owners:

- Fetch establishes the known family and catalog facts.
- Copy can run when its fact/source contract is sufficient.
- Source-image download can run independently once source URLs are known.
- Classification depends on downloaded source bytes.
- Visual planning depends on current facts and required source observations.
- ImageTask/Prompt compilation depends on accepted planning output.
- Generation depends on one current executable task and prompt.
- QA depends on a specific candidate plus bound same-child facts/references.
- Publish depends on current release eligibility and approval.
- Submit-ready template depends on complete family/business/copy/image/URL/template contracts.
- Delivery depends on a current verified workbook and current delivery assets.

Copy and image production are independent branches until template assembly. Within each branch, child/group/role/candidate work must retain its own identity and terminal state. A sibling failure may prevent a family-level deliverable, but must not erase or re-run successful sibling work.

The current batch dispatcher owns admission, leases, and spending. Queue fairness is by admission order among currently due jobs; due timestamps decide eligibility, not priority. A future retry must not block new work, and an eligible older retry must not be starved by a stream of later admissions.

The image resource ledger reserves host memory and response-volume headroom across processes. Terminal receipt bytes remain immutable audit files but must not remain counted as in-flight reservations; actual filesystem free space continues to gate new admissions.

Provider health/cooldown is shared across worker processes through the existing health ledger. The dispatcher wake revision must include the time-dependent active state for providers required by failed retryable tasks; otherwise an order can remain in exception after a cooldown expires. This wake never authorizes a new request by itself: the original owner still passes ledger admission and receipt checks.

## 4. Completion is a projection, not one boolean

Expose separate states/counts for:
1. order accepted and authorized;
2. known family inventory / facts;
3. copy group and child copy readiness;
4. image planning, generated candidates, QA and publication by child/role;
5. listing-ready (all required family, business, copy, template, image URL gates);
6. all-frozen-output/order complete;
7. delivery package committed and verifiable;
8. platform submission/acceptance, if ever implemented as a separate explicit capability.

A completed selected stage range is not a delivered order. A candidate file is not a QA pass. A QA pass is not a release approval unless currentness rules say so. An uploaded object is not a current verified URL. A workbook is not an accepted Amazon submission.

## 5. Failure containment principles

- Scope failures to the smallest owner: source, child, copy group, image role/task, candidate, URL, workbook field or order.
- Keep immutable source bytes, request/response receipts, accepted candidates, human decisions and delivery revisions.
- Retry only errors whose owner proves the original request was not sent or whose provider contract makes retry safe.
- Unknown POST outcomes remain fenced to their original logical owner and request identity until reconciled.
- Waiting for human input or an external response consumes no worker slot.
- Service outage pauses only work requiring that service; already prepared work on independent services may proceed.
- Never lower hard-fact, QA, release, template or delivery gates to increase throughput.
- Never reduce frozen family/role goals to make a batch appear complete.



### Draft template behavior

Draft template generation may consume a current but incomplete CopyV1 artifact. Rows with valid copy are rendered; absent child/parent copy remains blank and is exposed by the existing field/listing-data audit. Existing malformed rows or provenance mismatches still fail closed. Draft output remains `draft_with_blockers` and is never eligible for publish or delivery. Submit-ready continues to require a complete CopyV1, exact family row inventory, valid parent copy and all existing business/image/release gates.

## 6. Operational boundaries

The production workspace, order leases, budget policy and durable receipts remain mandatory. No code path may bypass the fixed ledger or create a new spending domain to escape an unknown outcome. Configuration changes that alter execution semantics require explicit reconciliation; credential rotation alone must not invalidate unrelated factual approvals.

The console should report task-level blockers and actionable owner/reason, not invent a second status authority. It may issue only existing scoped review/reconciliation actions.

## 7. Frozen operating decisions C01–C06

**C01 — Admission and completion.** `eligible` means the existing scoped preflight is ready; `needs_input` maps to its explicit field/source audit and the original exception/task records; `unsupported` means category/contract rejection before spending. These are descriptions, not new runtime states. Formal orders use `production:true`, `upload:true`, full discovered family, all frozen roles and all nine stages. No child/role disappears after a failure. The current budget commitment is bounded progressive work, not a guarantee that a given balance can complete the family. Strict mode uses the same ledger and cannot manufacture a completion guarantee. Price, stock, compliance and GTIN facts must come from the seller's applicable source, not a reference ASIN or an implementation default.

**C02 — Recovery.** Stage owners provide typed request outcome and reason; JobState projects task_status, reason_code, next_action, resume_condition and remote_request_allowed. Error words such as timeout/503 are not retry evidence. Known-unsent work uses the original bounded policy; unknown work waits for its original response or an explicit resolution. A complete malformed QA response is a protocol failure, not a factual inconclusive result. A valid inconclusive/failed factual check remains with the sole QA and existing human-review owner. A changed wake fingerprint is not permission to spend.

**C03 — Commit and maintenance.** The original worker self-registers PID, process creation time and lease before entering business code. Canonical artifacts use the existing ledger's activation guard around atomic replacement. An image-finalization child must still descend from that live registered process, under the same current lease; inherited environment variables alone are insufficient. The raw-evidence branch of that same guard excludes consistent-snapshot maintenance but does not require a live lease; late response bytes can therefore survive without promoting any current artifact. Normal writer lock order is job/owner lock, then the original maintenance lock, then a short SQLite transaction. Backup takes the maintenance lock first and attempts job locks non-blockingly; any occupied job lock aborts the snapshot instead of waiting in reverse order. No network or rendering runs inside the ledger transaction. Raw commits made inside that transaction reuse its maintenance exclusion. Files flush before rename/link; POSIX directory sync is supported. Windows directory durability and physical power-cut recovery are not claimed from process tests. Temporary atomic-write files are not snapshot members. Immutable native bodies, receipt metadata, current artifacts and the original ledger remain distinct authorities.

**C04 — One decision, one revision.** Console/CLI store an original action before work. An intent fixes order, child, role, task/prompt, old candidate SHA, reason, mode and revision. Only the original worker runs it; duplicate decisions cannot allocate revision 2 or erase a rejection. Saved bytes resume locally. A stale candidate alone never grants regeneration. Visual approval cannot override a deterministic identity/file gate. Read-only previews do not create action journals.

**C05 — Money.** The existing original ledger owns count caps, optional integer monetary upper bounds, pricing evidence, completion holds and all physical admissions. Unknown and unpriced history remains charged/reserved or unreconciled; NULL is never zero. Holds are bounded to current work and released on settlement. `authorize-budget` is the only budget-change path. The observed production policy remains schema 3 / count_only_trial / max_paid_calls 500, with 407 existing admissions; the remaining count is not a monetary authorization. No actual production policy/schema was modified during this remediation. Seller facts, current provider prices and a real monetary ceiling are not inferred.

**C06 — Service and delivery.** The chosen deployment is this Windows machine, current user, `D:\anaconda\python.exe`, loopback port 8766, original fixed ledger, and desktop exception notices; optional HTTPS webhook uses the same alerts. Task Scheduler only supervises `factory.py batch serve --dispatch`, with three restart attempts, one minute apart. It does not clear pause, modify a budget or decide an order. Service exit preserves the user's pause state. `/healthz` checks source identity, dispatcher/thread/heartbeat, overdue leases, queue claim progress and notice delivery; HTTP page availability alone is insufficient. Notices retry at most five times per channel configuration, retain a stable event identity, and acknowledgement never approves work. A delivered record means channel acceptance, not proof a person read it. Configuration is loaded from the existing workspace env files; no endpoint secrets enter status output.

URL retention is the seller's bound publication policy. verification_max_age_seconds is only the saved GET/SHA evidence freshness window, not object lifetime. Expiry does not authorize another PUT or indefinite maintenance. Archived ZIP bytes can remain downloadable while current listing eligibility is blocked. Real deployment, notice delivery, four-family quality and the 72-hour window require their own evidence.
