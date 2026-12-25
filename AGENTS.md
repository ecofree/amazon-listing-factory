# Permanent Repository Rules

These rules apply to audits, proposals and changes in this repository.

## Long-term image decisions (2026-12-16)

- 生产、修改、复算、测试和报告均在 D 盘项目进行。正式运行与验证默认使用项目 `.venv\Scripts\python.exe`。先核实际入口和文件指纹，不能把另一工作树修改当成当前生效版本。
- 构图排版先优化提示，选题先看整套信息。没写某卖点先看规划取舍，已选内容被删修程序，素材没送到修传递，回图偏离先核实发指令和附件。程序保留必需、点名用途和事实责任。规划模型决定卖点、文案、版式、裁片和可选图取舍，优先安排有独立展示价值的信息。
- 禁止强制卖点数、原文保留、原图覆盖率、强制图片去重、固定版式与裁片数。不增图片质量审核模型、出图后 OCR 拦截、自动重生成功图或全流程人工放行。
- 尺寸、数量、材质先查本款依据。仍不能确认的商品事实或业务规则，带具体实例、选项、影响及建议主动询问用户，不自行设通用限制。只对该问题保留未决，其余正常继续。
- 按回归记录跨轮累计同一根因的实际整改。第三次仍未解决，暂停自主继续修改该问题，列前后证据请用户判断。复测、补图和不同根因不混算，不按版本重置。此为工程工作方式，不增加生产门槛。

## 1. Delete Before Adding

- Start audits and proposals from the user's requirement and the first
  observed failure. Preferences and unconfirmed risks can stay observations.
  An audit may recommend no change.
- Before proposing a restriction in code or prompts, explain the harm it
  prevents and the closest valid case it must allow. Check whether an existing
  restriction caused the loss. Prefer deleting or narrowing it, or correcting
  the original decision at its source.
- Block only the affected work for a reliably identifiable violation of a
  requirement. Preserve protections for facts, required evidence and external
  actions. A sample's wording, layout or coordinates alone cannot define a
  general rule.

- A replacement is incomplete until the superseded runtime path, compatibility
  branch, cache reader, schema handler, and tests are deleted in the same task.
- Do not leave old implementations active, commented out, hidden behind a
  default-off flag, or silently reachable through fallback behavior.
- Do not add a second controller for facts, planning, prompts, candidates,
  publishing, or cache validity. Extend the current authority or replace and
  delete it.
- Before editing, identify the current call chain and list the code that will
  become obsolete. After editing, search again and remove it.

## 2. Code Size Is A Production Constraint

- Any existing production file above 2,000 lines must not grow. A change to
  such a file must produce a net line reduction or extract and delete an
  existing responsibility.
- New production modules should stay below 800 lines. New test modules should
  stay below 600 lines. Exceeding either limit requires explicit user approval.
- Do not create wrapper, synchronization, normalization, or compatibility
  layers merely to preserve an obsolete interface.
- Prefer fewer immutable artifacts and one-way data flow over duplicated fields
  that must later be synchronized.

## 3. Test Budget

- Tests cover the current reachable production chain only. Delete tests for
  retired behavior; do not preserve them as skipped or default legacy tests.
- Do not add tests for implementation details, duplicate an existing contract,
  or retain a regression test after its entire production path is deleted.
- For a proposed restriction, compare the failure with the closest valid
  variation in the same flow. Check what reaches the output, including silent
  omissions. If the valid case regresses, revise or drop the restriction
  instead of adding an exception for that sample.
  Reuse existing cases. Add only the smallest missing behavior test and
  merge overlapping tests in the same area.
- The default production suite must remain at or below 100 cases and finish
  locally within 60 seconds. If it exceeds either budget, stop feature work and
  slim the suite before continuing.
- Run targeted tests while editing. Run the production suite once at the end.
  Never run the historical/full discovery suite without explicit user request.
- Do not add SP-API tests before SP-API is implemented and active.

## 4. No Historical Job Work Unless Requested

- Do not scan, migrate, replay, clean, or delete historical `jobs/` content
  unless the user explicitly requests that exact operation.
- Current schemas and fingerprints invalidate old cache rows. Never silently
  migrate old cache or manifest data into the current production chain.
- Historical artifacts are evidence only; they are not production inputs.

## 5. Image Pipeline Discipline

- Keep one authority for each stage: observation, product truth, role contract,
  child-level visual plan, prompt compilation, generation, and
  publishing.
- Size and function images are reference-image edit tasks. Do not silently
  convert them into new product renders, local graphic composition, or
  single-image planning fallbacks.
- Program code controls facts and process. Gemini controls visual planning.
  The image model executes the validated edit contract. Deliver valid generated
  images immediately as local files. Do not add an image review model,
  aesthetic scoring, a separate OCR gate after generation, or automatic
  regeneration.
- Public publishing uses the current candidate, its provider provenance, and the
  validated same-child edit contract. Keep the bed frame lifestyle main-image
  exception. A missing or invalid required image stays visible as a task failure.
  An unresolved optional image does not block the listing workbook or package.
- Do not add a new fallback when a required stage fails. Fail explicitly and
  fix the responsible stage.
- When auditing or changing a shared stage, use the [production regression
  record](docs/生产流程回归记录.md#下次修改怎样使用这份记录) to trace the symptom,
  its cause and the valid behavior to preserve. After a substantive change
  or recurrence, update that record with the affected path, evidence and any
  open result.
  Keep first-pass outputs, missing slots, offline replays, and later revisions
  distinguishable. This record is for engineering and frozen tests.

## 6. Required Completion Report

Every code-change completion report must state:

- production files added, deleted, and modified;
- approximate lines added and deleted;
- obsolete runtime paths and tests physically removed;
- exact targeted tests and production suite run, including duration;
- for changed restrictions, what was removed or retained and the outcomes
  for both the failure and the valid case, including any unverified scope;
- work not verified with real generated outputs.

Passing tests alone is not proof of image quality. Do not claim image-generation
quality is fixed until actual generated images have been inspected.

## 7. Final Delivery Directory Layout

- Organize delivered images as `Fianl_pics/<family_key>/<child_asin>/<role>.<ext>`.
  Use an already known parent ASIN as family_key, otherwise the existing local
  parent SKU. Never fetch an external parent ASIN solely for export, or record
  a local SKU/child ASIN as an Amazon parent ASIN. Preserve existing directories.
  Preserve the existing `Fianl_pics` spelling. Never flatten child directories
  directly under `Fianl_pics`; derive parent-child membership from the batch's
  verified family mapping, not from filenames or visual similarity.
- Organize family templates as `Final_templates/<family_key>/<template_file>`.
  Keep each child's image URL manifest with that child's images.
- Preserve original successful images and unrelated existing delivery files.
  Do not regenerate images to reorganize delivery directories; verify copied
  or moved files against their source hashes and never silently overwrite
  different content with the same filename.
