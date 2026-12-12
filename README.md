# Amazon Listing Factory

This is the product-neutral foundation for Amazon listing automation. The reusable Amazon workflow lives in `core/`, and product-specific knowledge lives in `products/<category>/` plugins.

`products/<category>/manifest.yaml` declares the category lifecycle and required-role policy. `core/production.py` is the only production controller.

## Production and delivery

The local console shows the current workspace pause flag, eligible orders, required images, optional receipt waits, and the archived XLSM and ZIP for each delivered family. Production runs on the original enrolled lease. A new required image is published in the same invocation. Once required URLs and copy are ready the controller commits the formal package. A missing optional image can resume on evidence from its original request. See [workspace operations](docs/unattended_batches.md).

## Commands

Create the isolated project environment once:

```powershell
D:\anaconda\python.exe -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Ship the indexed working copies of `core/`, `products/`, `configs/`, `schemas/`, `scripts/`, `templates/`, `tests/` and `requirements.txt` together. The Windows scheduled task uses the interpreter passed to `Install-ProductionConsole.ps1`. Installation synchronizes dependencies and runs workspace validation and isolated regressions before registration. Supply site credentials and mount the existing workspace ledger separately. For an update, keep the service paused, verify the replacement with that interpreter, and bind the verified source revision before resuming.

Set the Python executable once before direct `factory.py` commands:

```powershell
$env:AMAZON_FACTORY_PYTHON = "D:\Amazon_pics\amazon_listing_factory\.venv\Scripts\python.exe"
```

List plugins:

```powershell
& $env:AMAZON_FACTORY_PYTHON D:\Amazon_pics\amazon_listing_factory\scripts\factory.py plugins
```

Validate plugins and provider policy:

```powershell
& $env:AMAZON_FACTORY_PYTHON D:\Amazon_pics\amazon_listing_factory\scripts\factory.py validate
```

Create a bed-frame job:

```powershell
& $env:AMAZON_FACTORY_PYTHON D:\Amazon_pics\amazon_listing_factory\scripts\factory.py new-job `
  --category bed_frame `
  --asin B0XXXXXXX `
  --brand YourBrand `
  --sku-prefix YBBF `
  --config D:\Amazon_pics\amazon_listing_factory\config.local.env `
  --template D:\Amazon_pics\BED_FRAME_test.xlsm
```

Run image production without public publishing or upload templates:

```powershell
& $env:AMAZON_FACTORY_PYTHON D:\Amazon_pics\amazon_listing_factory\scripts\factory.py run `
  --job D:\Amazon_pics\amazon_listing_factory\jobs\B0XXXXXXX_YYYYMMDDTHHMMSS `
  --stages fetch,copy,download,classify,brief,generate `
  --workers 2
```

Template-producing runs require real uploaded image URLs. Add `--upload` when stages include `template`.

If `--config` is omitted, the runner looks for `config.local.env` in this project.

Preview the resolved plan without network calls or subprocesses:

```powershell
& $env:AMAZON_FACTORY_PYTHON D:\Amazon_pics\amazon_listing_factory\scripts\factory.py run `
  --job D:\Amazon_pics\amazon_listing_factory\jobs\B0XXXXXXX_YYYYMMDDTHHMMSS `
  --dry-run
```

Register work in the [batch console or manifest](docs/unattended_batches.md) as an image test, selected-child production, or whole-family production. Resume failures on their original order. `job_state.json` records each stage and unresolved task.

For local maintenance, create a job directory and preview its image stages:

```powershell
& $env:AMAZON_FACTORY_PYTHON D:\Amazon_pics\amazon_listing_factory\scripts\factory.py new-job `
  --category artificial_tree `
  --asin B0C23PZ1KL `
  --brand YourBrand `
  --sku-prefix TREE `
  --config D:\Amazon_pics\amazon_listing_factory\config.local.env

& $env:AMAZON_FACTORY_PYTHON D:\Amazon_pics\amazon_listing_factory\scripts\factory.py run `
  --job D:\Amazon_pics\amazon_listing_factory\jobs\B0XXXXXXX_YYYYMMDDTHHMMSS `
  --stages fetch,download,classify,brief,generate --dry-run
```

The canonical stages are fetch, copy, download, classify, brief, generate, publish, and template. Valid generated images are delivered to the job-local `Fianl_pics` folder as soon as their bytes are committed. In a formal order, the current candidate, provider receipt and same-child contract determine publication eligibility. Paid requests require the enrolled order's spending authority. A failed image remains scoped to its role.

Persistent unattended batches use the existing production pipeline in isolated job processes:

```powershell
& .\.venv\Scripts\python.exe -B -X utf8 scripts/factory.py batch create --state runtime/production.sqlite --input my-batch.json
& .\.venv\Scripts\python.exe -B -X utf8 scripts/factory.py batch run --state runtime/production.sqlite
& .\.venv\Scripts\python.exe -B -X utf8 scripts/factory.py batch serve --state runtime/production.sqlite
```

See [the current batch input and operations guide](docs/unattended_batches.md) and [the continuity implementation / remaining work](docs/continuity_implementation_20261030/IMPLEMENTATION.md). New batches/CLI runs use explicit `progressive` execution; `strict` immediate-delivery preflight remains available. Partial source families preserve the full known target denominator, while independent assets can advance. Listing readiness and all-frozen-output completion are separate projections, not separate editable authorities. The retired `run_full_job.ps1` entry has been removed. Only new jobs explicitly listed in the manifest are enrolled. Normal stage execution remains in `production.run_job`; the batch ledger owns dispatch and spending only. Unknown provider results retain their original receipts. A bound receipt or source correction can wake its owning task. The console serves only on loopback.

A complete package is committed under `job/delivery/<revision>/listing-package.zip` only after current copy, release, publish and workbook gates pass. Downloads verify the commit and current file hashes. The package is not an Amazon acceptance receipt. Optional pending images stay visible in the release manifest and do not block a verified listing package.

Run fast production checks:

```powershell
powershell -ExecutionPolicy Bypass -File D:\Amazon_pics\amazon_listing_factory\scripts\run_fast_checks.ps1
```

Use this script as the normal production admission gate. Do not use
`python -m unittest discover -s tests` as a routine release gate;
`run_fast_checks.ps1` runs the explicit, budgeted modules for the current
reachable production path.

For offline image comparisons, follow the [frozen image review guide](docs/生产流程回归记录.md#冻结测试如何判断图片可用性).
Run `python -m tests.frozen_first_round --help` for the inventory, receipt and observation inputs.
The report separates factual accuracy, intended use, design execution and rework. No score dispatches a job.

See `docs/operator_runbook.md` for production upload, image production dry runs, template enrichment, and image policy details.

Visual planning uses Zivv `gemini-3.8-flash-tiered` with `ZIVV_API_KEY`.
It is the only planning route in the production registry. Source images are classified by local rules.

Run and record a live smoke test for an enabled visual-planning route when provider connectivity needs verification:

```powershell
& $env:AMAZON_FACTORY_PYTHON D:\Amazon_pics\amazon_listing_factory\scripts\factory.py provider-smoke `
  --provider zivv_gemini_38_flash_tiered_visual_planning --scope visual_planning --write-result
```

## Core Responsibilities

- Fetch source ASIN data and raw images.
- Validate the strict `ProductFamilyV3` input and produce exact-grouped `CopyV1` AI copy.
- Download each source URL once, validate its bytes/SHA, and reuse successful downloads on resume.
- Form one immutable `FinalSourceIntentV2` per downloaded source with deterministic rules and visual recovery only for genuinely ambiguous evidence; child-level arbitration selects at most one size source without mutating completed rows.
- Create one model-authored `VisualDesignKitV21` per selected child: one shared family art direction plus source-bound creative briefs. It cannot define product facts or structure.
- Build independent `ImageTaskV13` reference-edit contracts and precompile immutable `ImagePromptV2` rows during brief formation. Generation reads those prompts and never replans or repairs them at runtime.
- Run image generation providers.
- Deliver the candidate immediately. Public storage requires the current source and provider bindings.
- Publish `ReleaseManifestV6`-approved required roles to R2 without retransmitting unchanged candidate SHAs.
- Build Amazon template plans through category adapters.
- Write audit, provenance, and final status reports.

## Product Plugin Responsibilities

Each product plugin owns category-specific rules:

- Amazon product type and template mapping.
- Variation dimensions.
- Product facts and spec extraction.
- Image role definitions.
- Product preservation rules.
- Scene/style rules.
- Source-bound publication, candidate integrity and durable receipt policies.
- Source-bound human visual checks.
- Copy constraints.
- Category risk rules.

## Product Plugins

`bed_frame`, `artificial_tree`, `bathroom_cabinet`, and `medicine_cabinet` use the same production controller and each declares one required-role policy and main-image strategy. Bed frames use a product-first lifestyle main image; the other enabled categories require a white external canvas. Cabinet contents on intended storage surfaces may remain when they do not hide product structure. `FinalSourceIntentV2` selects main from the reliable observed appearance reference rather than fixing source_00, assigns one final role to every usable source, uses rich multi-measurement evidence for the single size authority, and recovers every other decodable product image as scene or func; only an unusable source remains `review_required`. `VisualDesignKitV21` gives the child planner one visual-plan authority, including evidence-scoped copy and original photo selection, without allowing it to redefine catalog facts. Every executable `ImageTaskV13` has one primary editable view; same-child auxiliary evidence and explicitly approved design references have separate declared purposes. Product facts come from `ProductFamilyV3`, and auxiliary images do not authorize new geometry. Scene, function, and size never fall back to main; without an actual size authority the size task remains pending evidence instead of inventing a spec-only render. Generation validates image integrity and source binding and delivers each candidate locally. The release manifest verifies the current candidate and same-child evidence for public publishing. `office_chair` is unsupported and is rejected by validation, job creation, and production entry points.

`RunScopeV5` fixes the complete child/source inventory when a job is first scoped. Every successfully classified main, scene, function, and size source forms its own image task. Ambiguous sources remain explicit as `review_required` and can receive a SHA-bound role decision with `factory.py review-source-role`; template slot limits are applied later with an audit instead of silently shrinking the generation inventory.

## Provider Policy

Image generation providers must be selected through configuration. `apimart_official` is explicitly forbidden and should never be used for production image generation.

## API Registry

New API gateways can be added without code changes through the API Registry.
Copy `configs/api_registry.example.json` to `configs/api_registry.json`, or set
`AMAZON_FACTORY_API_REGISTRY` to a JSON object/list in `config.local.env`.

Registry entries are routed automatically:

- Gemini handles visual planning before generation. Local rules classify source images, with OCR supplying text when needed.
- `gpt-image-2*` models join the image-generation provider pool.

Image generation `api_type` values:

- `openai_images_edit` sends multipart requests to OpenAI-compatible `/images/edits` gateways.

For an OpenAI-compatible image edit gateway, set `base_url` to the provider's `/v1`
base URL. The registry will call `base_url + "/images/edits"` automatically:

```json
{
  "name": "example_gpt_image_2",
  "family": "image_generation",
  "scope": "image_generation",
  "api_type": "openai_images_edit",
  "base_url": "https://images.example.com/v1",
  "key_env": "IMAGE_PROVIDER_API_KEY",
  "model": "gpt-image-2",
  "enabled": true
}
```

Use `key_env` for shared configs, then put the actual token in `config.local.env`.
For a private local-only `AMAZON_FACTORY_API_REGISTRY` payload, `api_key` is also supported.
Do not put secrets in `configs/api_registry.json` if the file will be shared.

## Reference-image editing

The child visual planner selects original photographs and observed product instances by ID.
The generator receives the editable photograph, selected same-child product or measurement
evidence and any explicitly approved design references. A complete, source-bound plan can
go straight to image generation. Existing request receipts retain the actual attachments sent.

VisualDesignKitV21 binds each role to its source evidence and visual plan. The original receipt records the actual inputs for each historical delivery. Public publishing uses the current candidate and its verified source and provider bindings.

Native images are checked before sizing: non-solid, square, 1024..4096 pixels;
output bytes <=32 MiB, response envelope <=48 MiB, pixels <=16,777,216.
Required white mains need source-bound factual confirmation of the full external background; white edge pixels do not prove it. Uncertain background evidence requires human resolution.
Rejected output retains its paid receipt; resume does not pay for another result.
There is no global automatic unknown-result replacement path. A current, unconsumed operator authorization
permits one bound replacement for its original receipt. Different
accounts/model aliases at one gateway share transport cooldown and one half-open probe.
An operator may explicitly authorize one replacement using `factory.py resolve-image-response --job <job-dir>`
with `--action approve_one_resend --receipt <job-relative-receipt> --reason <evidence>`.
Do not use `confirmed_not_generated` for a rejected paid output: rejection does not
prove the remote provider did not generate or charge. See `docs/architecture.md`.

For bounded debug generation, `factory.py run --job <job> --stages generate --generation-tasks selection.json`
accepts a nonempty JSON list of `{child, role, task_fingerprint}`. All entries and their
prompts validate before run/stage state writes or brand changes; `--dry-run` uses the
same read-only validation without candidate/receipt recovery. Empty file paths and
explicit empty lists are rejected (Python APIs use `None` for normal, unfiltered execution).
This option cannot be combined with production, other stages or brand-brief changes.

After an accepted limited invocation, repeat its explicit selection or acknowledge
returning to the current RunScope with `--all-generation-tasks`. Omitting the selection
on resume never silently expands it. The acknowledgement does not expand child scope,
clear receipts, or permit an unknown-result resend. Ordinary jobs that have never used
limited execution need no extra flag.

`generation_invocation` reports this call's requested/completed/failed/blocked/not_run
counts and selection SHA; full-job completeness remains separate. The generate stage
records the current invocation; partial coverage cannot mark the whole job complete. Unselected tasks stay in the inventory;
existing candidates retain their task fingerprints and are reused on full-scope resume.
A full source gallery is still planned before selecting generated test outputs.


## Production Readiness 1.0 — engineering plan

### Phase 6 offline acceptance runner

Run the curated suite, targeted unattended process/provider contracts and synthetic 100-order ledger drill together with:

```powershell
& $env:AMAZON_FACTORY_PYTHON -B D:\Amazon_pics\amazon_listing_factory\scripts\run_readiness_checks.py --report test_runs\production_readiness_offline_report.json
```

This runner never performs live provider calls or uploads. Its report explicitly marks real image quality, four-category live delivery and long-running soak as untested.

The branch subsequently advanced to `15a9d5c` with a test-fixture correction: the draft template integration test now loads the real `bed_frame` plugin. The final acceptance handoff uses this latest verified HEAD.

### Phase 6 implementation

The 2026-11-13 offline report covered OS-level dispatcher kill/restart and competing dispatcher processes. GitHub Actions run [43402323893](https://github.com/ecofree/amazon-listing-factory/actions/runs/43402323893) passed on Ubuntu and Windows; the curated suite passed 100/100 in 55.505 seconds. See [OS-level recovery report](docs/production_readiness_1/OS_LEVEL_DISPATCHER_AND_REVIEW_CRASH_20261113.md). This remains synthetic stage execution, not live production acceptance.

The offline CI workflow is being extended to run process-recovery and synthetic ledger tests on `windows-latest`, matching the production operator environment. Both Ubuntu and Windows jobs must pass before the offline engineering gate is green.

The Windows job now also exercises descendant process-tree termination using the same helper as the curated test runner. Its result must be verified by GitHub Actions before cross-platform process recovery is considered accepted.

### Phase 7 — Codex handoff

The final local/live acceptance instructions are in [CODEX_FINAL_ACCEPTANCE.md](docs/production_readiness_1/CODEX_FINAL_ACCEPTANCE.md). They distinguish offline engineering checks from authorized real-provider, four-category and 72-hour acceptance.

### Phase 5 implementation

The [Phase 5 report](docs/production_readiness_1/PHASE5_IMPLEMENTATION.md) records the earlier gates. Current generation delivers local images as each candidate is committed. Public release requires a candidate-bound human decision, verified URLs and a full-family workbook for submit-ready delivery.

### Phase 4 implementation

Persistent provider cooldown state is now part of the original order's recovery revision for failed service-dependent tasks. When a cooldown expires, the existing dispatcher can wake that order without requiring a credential/configuration edit; unknown requests and local/contract blockers remain excluded. See the Phase 4 implementation record. This is synthetic state-transition coverage, not a live provider failover test.

### Phase 3 implementation

Batch dispatch uses due time as an eligibility filter and admission order among eligible jobs, preventing retry starvation. Image resource accounting now releases terminal response-envelope reservations while preserving immutable receipt files; real free disk remains the final capacity check. See the Phase 3 implementation record. Fairness/resource assertions were added inside existing default-suite test methods; they have not been executed here.



Batch dispatch now uses due time only as an eligibility filter and preserves original SQLite admission order among eligible orders. This prevents a constant stream of new due=0 orders from starving older retries, while future-due retries do not block new work. See the Phase 3 implementation record. Fairness tests were added inside an existing default-suite test method; they have not been executed here.

### Phase 2 implementation

The shared durable service receipt owner now recovers an orphaned request as known-unsent only when its receipt proves the worker died before `submission_call_started`, with no saved response. A request that crossed the persisted transport checkpoint remains unknown and fenced. See the Phase 2 implementation record. This is an offline recovery-path change; fault-injection tests have not been run here.

### Phase 1 implementation

The first workflow change allows draft templates to expose current successful CopyV1 rows while keeping missing rows blank and audited; submit-ready still requires the complete family copy contract. A recorded stage failure also cannot be hidden by family release completion. See [Phase 1 implementation record](docs/production_readiness_1/PHASE1_IMPLEMENTATION.md). Runtime tests and workbook inspection remain required before acceptance.



The target is safe unattended batch production: independent progress across copy and image work, bounded recovery, order isolation, verified listing delivery, and human escalation only when evidence or authority is missing. This is an engineering target, not a statement that live production has been accepted.

Phase 0 baseline specifications are maintained in [docs/production_readiness_1/](docs/production_readiness_1/):

- [Production architecture](docs/production_readiness_1/PRODUCTION_ARCHITECTURE.md)
- [Task dependency map](docs/production_readiness_1/TASK_DEPENDENCY_MAP.md)
- [State transition specification](docs/production_readiness_1/STATE_TRANSITION_SPEC.md)
- [Failure and recovery matrix](docs/production_readiness_1/FAILURE_RECOVERY_MATRIX.md)
- [Baseline gap audit](docs/production_readiness_1/PRODUCTION_GAP_AUDIT.md)
- [Production acceptance plan](docs/production_readiness_1/PRODUCTION_ACCEPTANCE_PLAN.md)

The baseline is the `codex/model-native-image-refactor` branch at `a74dc61542360ca1ae8ccb30194380d2921cafc9`. Synthetic engineering tests, real-provider acceptance, four-category delivery, spend reconciliation and 72-hour operation are separate gates. No live paid requests or production uploads are authorized by these documents.

### Offline CI

Latest verified run: [43373829371](https://github.com/ecofree/amazon-listing-factory/actions/runs/43373829371) on `7ced838b`; it includes eight real local synthetic child processes launched by the actual batch dispatcher, a measured three-worker peak, one isolated child failure and seven completed orders.

Latest verified run: [43372803029](https://github.com/ecofree/amazon-listing-factory/actions/runs/43372803029) on `f618b4d0`; it also exercised the actual batch dispatcher loop with eight synthetic orders and three worker slots, isolating one failed order while seven completed.

Latest verified offline CI pass: [run 43371675918](https://github.com/ecofree/amazon-listing-factory/actions/runs/43371675918) on `e555854b` (100 curated tests, 5 targeted tests and 100 synthetic ledger families). This is not live-provider, real-image, four-category delivery or 72-hour acceptance.



The `Production Readiness (offline)` GitHub Actions workflow runs on pushes and pull requests to `codex/model-native-image-refactor`. It installs only `requirements.txt`, runs `scripts/run_readiness_checks.py`, and uploads the JSON report. It has no provider credentials, performs no live requests/uploads, and is not live-production acceptance.
