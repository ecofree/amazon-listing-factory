from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .image_reference_context import AttachmentRegionMissing, reference_prompt, measurement_attachment, source_attachment
from .measurement_sources import MEASUREMENT_MODES, MEASUREMENT_PRECEDENCE, OPTIONAL_SOURCE_MARKS, SOURCE_ANNOTATION_RULE
from .design_reference_library import DEMONSTRATION_LAYOUT, MEASUREMENT_LAYOUT, UNFRAMED_TEXT, product_view_direction, unframed_direction
from .image_task_inputs import task_renderable_text, role_art_direction
from .io import local_read_issue, write_bytes_atomic, write_jsonl
from .plugin import ProductPlugin
from .paths import resolve_job_owned_path
from .status import input_revision_id, logical_task_id


PROMPT_CONTRACT_VERSION = "child-direction-gpt-design-v121-scoped-surface"
IMAGE_PROMPT_SCHEMA_VERSION = "image-prompt-v2"
IMAGE_PROMPT_POLICY_VERSION = "faithful-art-direction-projection-v94-selected-measurement-values"
IMAGE_PROMPT_ARTIFACT = "image_prompts_v2.jsonl"
_RENDER_TEXT_BEGIN = "<RENDERABLE_TEXT>"
_RENDER_TEXT_END = "</RENDERABLE_TEXT>"
_FORBIDDEN_SCHEMA_TEXT = ("item weight unit", "source_size_metadata")
_PROMPT_ROW_FIELDS = {"schema_version", "policy_version", "category_id", "child", "role", "role_family", "task_fingerprint", "prompt_contract_version", "renderable_text", "status", "error", "prompt", "prompt_sha256", "prompt_path", "input_revision_id", "prompt_fingerprint"}


class ImagePromptError(RuntimeError):
    pass


def build_image_prompts(*, job_dir: str | Path, plugin: ProductPlugin, work_children: tuple[str, ...] = ()) -> dict[str, Any]:
    """Compile every ready ImageTask before brief can report success."""
    from .image_tasks import read_image_tasks

    job = Path(job_dir).resolve()
    from .run_scope import execution_children
    selected=execution_children(job,work_children)
    tasks = read_image_tasks(job,category_id=plugin.category_id,children=selected)['tasks']
    rows = compile_image_prompts(job,tasks,write=True,replace_children=selected if work_children else None)
    failures = prompt_formation_failures(rows, tasks)
    return {
        "schema_version": IMAGE_PROMPT_SCHEMA_VERSION,
        "prompts": rows,
        "tasks": [
            {
                "logical_task_id": logical_task_id("brief", child=row["child"], role=row["role"]),
                "input_revision_id": row["input_revision_id"],
                "child": row["child"],
                "role": row["role"],
                "status": "success",
            }
            for row in rows if row["status"] == "ready"
        ],
        "failures": failures,
    }


def compile_image_prompts(job: Path,tasks: list[dict],*,write=False,replace_children=None) -> list[dict]:
    """One projection for normal formation and explicit zero-model reprojection."""
    rows=[_prompt_row(job,task,write_trace=write) for task in tasks]
    if write:write_jsonl(job/'reports'/IMAGE_PROMPT_ARTIFACT,rows, replace_children=replace_children, activation=True)
    return rows


def prompt_formation_failures(
    prompt_rows: list[dict[str, Any]], tasks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    task_by_key = {(str(row.get("child")), str(row.get("role"))): row for row in tasks}
    return [
        _prompt_failure(task_by_key[(str(row["child"]), str(row["role"]))], str(row.get("error") or "prompt formation blocked"))
        for row in prompt_rows
        if row.get("status") == "blocked"
        and (str(row.get("child")), str(row.get("role"))) in task_by_key
        and task_by_key[(str(row.get("child")), str(row.get("role")))].get("formation_status") == "ready"
    ]


def read_image_prompts(job_dir: str | Path, *, category_id: str = "", task_keys: set[tuple[str,str]] | None = None) -> dict[str, Any]:
    path = Path(job_dir) / "reports" / IMAGE_PROMPT_ARTIFACT
    if not path.is_file():
        raise ImagePromptError(f"ImagePromptV2 is missing: {path}")
    from .io import read_image_inventory
    def validate(row):
        if set(row) != _PROMPT_ROW_FIELDS:
            raise ImagePromptError('Invalid prompt inventory row')
        validate_image_prompt(row)
        if row.get('status') == 'ready':
            _validate_prompt_trace(Path(job_dir).resolve(), row)
    rows, issues = read_image_inventory(path, validate, category_id=category_id, task_keys=task_keys)
    return {"schema_version": IMAGE_PROMPT_SCHEMA_VERSION, "prompt_count": len(rows), "prompts": rows, "issues": issues}


def refresh_reviewed_slot(job,plugin,child,role):
    """Finish the local task and prompt after a paid role revision, including after a restart."""
    from .image_tasks import image_tasks_current,build_image_tasks,read_image_tasks
    keys={(child,role)}
    if not image_tasks_current(job,plugin,include_optional=True,task_keys=keys):
        build_image_tasks(job_dir=job,plugin=plugin,include_optional=True,work_children=(child,))
    if not _prompt_artifact_current(job,plugin,task_keys=keys):
        build_image_prompts(job_dir=job,plugin=plugin,work_children=(child,))
    return next(t for t in read_image_tasks(job,task_keys=keys)['tasks'] if (t['child'],t['role']) in keys)


def image_prompts_current(job_dir: str | Path, plugin: ProductPlugin) -> bool:
    try:
        from .image_tasks import image_tasks_current
        return image_tasks_current(job_dir, plugin, include_optional=True) and _prompt_artifact_current(job_dir, plugin)
    except Exception:
        return False


def _prompt_artifact_current(job_dir: str | Path, plugin: ProductPlugin, *, task_keys=None) -> bool:
    """Prompt-only projection after the caller has validated the task snapshot in this invocation."""
    try:
        job = Path(job_dir).resolve()
        from .image_tasks import read_image_tasks
        actual = read_image_prompts(job, category_id=plugin.category_id,task_keys=task_keys)['prompts']
        tasks = read_image_tasks(job, category_id=plugin.category_id,task_keys=task_keys)['tasks']
        if task_keys is not None:
            actual = [row for row in actual if (row['child'],row['role']) in task_keys]
            tasks = [row for row in tasks if (row['child'],row['role']) in task_keys]
            if {(t['child'],t['role']) for t in tasks} != task_keys:
                return False
        expected = [_prompt_row(job, task, write_trace=False) for task in tasks]
        return {
            (row["child"], row["role"]): row["prompt_fingerprint"] for row in actual
        } == {
            (row["child"], row["role"]): row["prompt_fingerprint"] for row in expected
        }
    except Exception as exc:
        if local_read_issue(exc):raise OSError(local_read_issue(exc)) from exc
        return False


def image_branch_currentness(job_dir: str | Path, plugin: ProductPlugin, *, task_keys=None) -> tuple[bool, str]:
    """Check the immutable image branch in causal order without rebuilding it."""
    from .asset_manager import download_artifacts_current
    from .final_source_intents import final_source_intents_current
    from .image_tasks import image_tasks_current, read_image_tasks

    children = {key[0] for key in task_keys} if task_keys is not None else None
    source_keys = None
    if task_keys is not None:
        from .planning_identity import consumed_source_ids
        from .measurement_sources import alternate_size_diagram
        from .visual_design_kit import read_visual_design_kits
        try:
            tasks = read_image_tasks(job_dir,category_id=plugin.category_id,task_keys=task_keys)['tasks']
            kits = read_visual_design_kits(job_dir,plugin=plugin)['children']
        except (ValueError, OSError, RuntimeError) as exc:
            return False, f'ImageTask: {local_read_issue(exc) or exc}'
        scoped = [t for t in tasks if (t['child'], t['role']) in task_keys]
        if not scoped:
            return False, 'ImageTask: selected output has no formed task'
        ready = [t for t in scoped if t['formation_status'] == 'ready']
        if not ready:
            return False, 'ImageTask: ' + '; '.join(dict.fromkeys(t['formation_reason'] for t in scoped))
        task_keys = {(t['child'], t['role']) for t in ready}
        children = {t['child'] for t in ready}
        source_keys = set()
        for task in ready:
            child = task['child']
            source_keys.add((child,task['source_index']))
            kit = kits.get(child) or {}
            brief = next((b for b in kit.get('image_briefs',[]) if b['role']==task['role']), {})
            sources = kit.get('source_references', [])
            ids = consumed_source_ids(brief, sources)
            diagram = task['measurement_authority'].get('source_annotations', {}).get('source_id')
            if witness := alternate_size_diagram(task['role'], diagram, sources):
                ids.add(witness)
            ids.update(ref.get('source_id') for ref in task['generation_references'])
            ids.update(group.get('source_id') for group in task['measurement_authority']['measurement_groups'])
            source_keys.update((child,int(s[7:])) for s in ids if isinstance(s,str) and s.startswith('source_') and s[7:].isdigit())
    ok, reasons = download_artifacts_current(job_dir, children=children,source_keys=source_keys)
    if not ok:
        return False, "DownloadManifest: " + "; ".join(reasons)
    ok, reasons = final_source_intents_current(job_dir, plugin, children=children,source_keys=source_keys)
    if not ok:
        return False, "FinalSourceIntent: " + "; ".join(reasons)
    # ImageTask currentness already projects each current child kit and emits
    # blocked rows for missing/stale child kits.  Requiring global kit
    # completeness here would make one failed child suppress ready siblings.
    for label, check in (
        ('ImageTask', lambda path, active_plugin: image_tasks_current(path, active_plugin, include_optional=True, task_keys=task_keys,source_keys=source_keys)),
        ('ImagePrompt', lambda path, active_plugin: _prompt_artifact_current(path, active_plugin, task_keys=task_keys)),
    ):
        try:
            current=check(job_dir,plugin)
        except OSError as exc:
            return False, f'{label} local read failed ({type(exc).__name__}): {exc}'
        if not current:
            return False, f"{label} content or its consumed evidence changed"
    return True, ""


def require_current_image_branch(job_dir: str | Path, plugin: ProductPlugin, *, task_keys=None) -> None:
    """Validate structure globally, execution currentness in the consumed scope."""
    current, reason = image_branch_currentness(job_dir, plugin, task_keys=task_keys)
    if not current:
        raise ImagePromptError(f"Image branch is not current: {reason}")


def prompt_for_task(prompt_artifact: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    matches = [
        row for row in prompt_artifact.get("prompts") or []
        if isinstance(row, dict)
        and row.get("child") == task.get("child")
        and row.get("role") == task.get("role")
    ]
    if len(matches) != 1:
        raise ImagePromptError(f"ImagePromptV2 row is missing or duplicated for {task.get('child')}/{task.get('role')}")
    row = matches[0]
    validate_image_prompt(row)
    if row["task_fingerprint"] != task.get("task_fingerprint"):
        raise ImagePromptError("ImagePromptV2 does not match current ImageTask")
    if row["status"] != "ready":
        raise ImagePromptError(str(row.get("error") or "Image prompt formation is blocked"))
    return row


def validate_image_prompt(row: Any) -> None:
    if not isinstance(row, dict) or row.get("schema_version") != IMAGE_PROMPT_SCHEMA_VERSION:
        raise ImagePromptError("Invalid ImagePromptV2")
    if set(row) != _PROMPT_ROW_FIELDS:
        raise ImagePromptError(f"ImagePromptV2 has unknown or missing fields: {sorted(set(row) ^ _PROMPT_ROW_FIELDS)}")
    required = (
        "policy_version", "category_id", "child", "role", "role_family",
        "task_fingerprint", "input_revision_id", "prompt_contract_version",
        "status", "prompt_fingerprint",
    )
    missing = [key for key in required if row.get(key) in (None, "", [], {})]
    if missing or row.get("policy_version") != IMAGE_PROMPT_POLICY_VERSION:
        mismatch = ""
        if row.get("policy_version") != IMAGE_PROMPT_POLICY_VERSION:
            mismatch = (
                f" policy_version found={row.get('policy_version')!r} "
                f"expected={IMAGE_PROMPT_POLICY_VERSION!r}; task_fingerprint={row.get('task_fingerprint')!r}"
            )
        raise ImagePromptError(
            f"ImagePromptV2 is incomplete: missing={missing};{mismatch} "
            "regenerate the current ImagePrompt artifact from the active ImageTask"
        )
    if row["status"] not in {"ready", "blocked"}:
        raise ImagePromptError("ImagePromptV2 status is invalid")
    if row["status"] == "ready":
        if not row.get("prompt") or not row.get("prompt_path") or not row.get("prompt_sha256"):
            raise ImagePromptError("Ready ImagePromptV2 has no immutable prompt")
        if hashlib.sha256(str(row["prompt"]).encode("utf-8")).hexdigest() != row["prompt_sha256"]:
            raise ImagePromptError("ImagePromptV2 prompt SHA changed")
        assert_prompt_contract(str(row["prompt"]), role=str(row["role_family"]), renderable_text=list(row.get("renderable_text") or []))
    if row.get("prompt_fingerprint") != _prompt_fingerprint(row):
        raise ImagePromptError("ImagePromptV2 content changed")


def compile_task_prompt(
    *, task: dict[str, Any], targeted_edit: bool = False, revision_goal: str = '',
) -> str:
    """Project one complete ImageTask without adding design decisions."""
    if task.get("formation_status") != "ready":
        raise ValueError("Blocked ImageTask cannot compile a prompt")
    role = str(task.get("role_family") or "")
    art_direction = task.get("family_art_direction")
    if not isinstance(art_direction, dict):
        raise ValueError("ImageTask has no child gallery direction")
    edit = task.get("edit_contract") if isinstance(task.get("edit_contract"), dict) else {}
    main_policy = str((task.get("category_image_policy") or {}).get("main_image_policy") or "")
    image_direction = task["image_direction"]
    if role in {'main', 'scene'}:
        from .image_task_inputs import display_quantity_issues
        selected = (edit.get('product_selection') or {}).get('selected', [])
        quantity_issues = display_quantity_issues(image_direction, sum(row.get('sale_membership') == 'product' for row in selected),
            str((task.get('product_facts') or {}).get('product_type') or task.get('category_id') or ''))
        if quantity_issues:
            raise ValueError('; '.join(path + ': ' + message for path, message in quantity_issues.items()))
    art_direction = role_art_direction(art_direction, image_direction, role, main_policy=main_policy,
        image_policy=task.get('category_image_policy') or {})
    renderable = task_renderable_text(task)
    source_diagram = role == 'size' and task['measurement_authority'].get('mode') == 'source_image'
    optional_marks = task['measurement_authority'].get('optional_source_marks')
    if targeted_edit:
        text_rule = ("Preserve correct candidate copy and its existing placement except for text moves or changes explicitly required by the requested correction. "
                     "Keep each correct label with its part, operating state and measurement endpoints. Use only the approved strings and measurements for the change; do not re-render unaffected text.")
    elif source_diagram:
        text_rule = ('Use the authored copy and selected measurement labels at their bound locations. '
                     'Set each selected span and standalone specification in the new layout, including specifications printed in the source footer. Remove promotional wording and decorative backing.')
        if optional_marks:text_rule += ' ' + OPTIONAL_SOURCE_MARKS
    elif optional_marks:
        text_rule = ("Use authored copy once. " if renderable else "Add no display copy. ") + OPTIONAL_SOURCE_MARKS
    elif renderable:
        text_rule = "Render only the authored strings below once each and ROLE's selected measurement labels at their associated locations; goals and reference text are not additional copy."
    elif task['measurement_authority'].get('mode') in MEASUREMENT_MODES:
        text_rule = 'Use only the measurement labels authorized in ROLE, with readable unit spacing.'
    else:
        text_rule = "No added marketing text, captions or decorative overlays."
    if not targeted_edit:
        if role in {'func','size'} and not source_diagram:
            text_rule += " Discard the original caption strip."
            text_rule += (" Keep visible operating settings, fit and load markings at their original parts." if role == 'func' and not optional_marks else
                          " Remove unselected source headlines. Keep source-native operating states." if optional_marks
                          else " Remove original marketing headlines. Preserve the diagram inscriptions specified in ROLE and TEXT.")
        text_rule += (
            " Retain factual product markings; remove third-party branding, endorsements, customer ratings and survey credits from the source artwork. Only explicitly authorized display copy may carry a listing-brand endorsement. "
            "Ordinary unbranded prop text is allowed on permitted props, not as product evidence. No invented brands, model labels or pseudo-text."
        )
    if role == 'size' or role == 'func' and targeted_edit:
        text_rule += (" Copy roles: first string is the title; remaining strings follow their target associations."
                      if task['display_copy_contract'].get('title') else
                      " Copy roles: no title; authored strings follow their target associations.")
    goal = '' if targeted_edit else planned_shot(task)
    if role == 'main' and main_policy == 'white_background' and image_direction['environment_mode'] == 'designed_environment':
        goal = "Show the selected sold items together on pure white. Use the references for their actual sizes, poses and visible contacts. Remove the photographed setting."
    if revision_goal and not targeted_edit:
        goal += "\nChange only the requested aspects of this shot. Keep its other actions, contacts, exclusions and approved copy. Requested change: " + unframed_direction(_execution_direction(revision_goal.strip(),task))
    creation, inventory_marker, inventory = str(edit.get("create") or "").strip().partition("\nKeep these selected instances from attachment 1")
    selection = edit.get('product_selection') or {}
    needs_locators = selection.get('excluded') or role in {'main','scene'} and len(selection.get('selected', ())) > 1
    source_inventory = ("\nItems and source locators:" + _source_locators(inventory)
                        if inventory_marker and not targeted_edit and needs_locators else "")
    measurements = (_measurement_content(task['measurement_authority'],task['generation_references'],
                    authored_text=renderable, source_diagram=source_diagram, targeted_edit=targeted_edit) if task['measurement_authority'].get('mode') in MEASUREMENT_MODES else '')
    layout = {'func': DEMONSTRATION_LAYOUT, 'size': MEASUREMENT_LAYOUT}.get(role, '')
    prompt = "\n\n".join((
        f"IMAGE EDIT BRIEF {PROMPT_CONTRACT_VERSION}",
        "[ROLE]\n" + ("Repair the selected candidate; preserve correct composition, staging and product details outside the requested correction. Do not automatically reuse source coordinates on the candidate. Source position or scale is a restoration target only when the correction explicitly requests it; move conflicting text or graphics only when that move is explicitly authorized.\n"
                        + "Keep the current people, clothing, reflections, props and backgrounds unchanged outside that correction.\n"
                        + revision_goal.strip()
                       if targeted_edit else creation + "\n" + goal + "\n" + _line("Edit", edit["replace"]) + "\n" + layout)
        + "\n" + _line("Preserve", edit["preserve"])
        + ("\n" + measurements if measurements and not source_diagram else ""),
        "[REFERENCE]\n" + reference_prompt(task["generation_references"], design_transfer=image_direction["design_transfer"],
            detail=image_direction['presentation'].get('detail_panel'), targeted_edit=targeted_edit, unframed_copy=True,project_text=lambda text:_execution_direction(text,task)) + source_inventory
        + (_copy_associations(task, targeted_edit=targeted_edit) if role in {'func', 'size'} else "")
        + (_joint_reference_notes(task,targeted_edit=targeted_edit) if role == 'func' else "")
        + ("" if targeted_edit else "\n" + _source_view(task, role, needs_locators)) + "\n" + _product_constraints(task, edit, targeted_edit=targeted_edit),
        "[STYLE]\n" + _child_art_direction(
            art_direction, role,
            main_policy=main_policy,
            environment_mode=image_direction['environment_mode'],
            targeted_edit=targeted_edit,
        ) + "\n" + _presentation_system(
            art_direction,
            role=role, has_measurements=task['measurement_authority'].get('mode') in MEASUREMENT_MODES,
            has_title=bool(task['display_copy_contract'].get('title')), has_labels=bool(task['display_copy_contract'].get('labels')),
            targeted_edit=targeted_edit,
        ),
        "[TEXT]\n" + text_rule + ("\n" + measurements if source_diagram else "") + ("\n" + _render_text_block(renderable) if renderable else ""),
        "[OUTPUT]\nReturn one square Amazon US image only. No commentary, watermark, or unapproved content.",
    )).strip()
    from .image_reference_context import canonical_selection_text
    prompt = canonical_selection_text(prompt)
    assert_prompt_contract(prompt, role=role, task=task)
    return prompt


def assert_prompt_contract(
    prompt: str, *, role: str = "", task: dict[str, Any] | None = None,
    renderable_text: list[str] | None = None,
) -> None:
    required = (
        f"IMAGE EDIT BRIEF {PROMPT_CONTRACT_VERSION}", "[ROLE]", "[REFERENCE]",
        "[STYLE]", "[TEXT]", "[OUTPUT]",
    )
    missing = [value for value in required if value not in prompt]
    if missing:
        raise ValueError(f"Compiled image brief is incomplete: {missing}")
    if task is None and renderable_text is None:
        return
    strings = list(renderable_text if renderable_text is not None else task_renderable_text(task or {}))
    normalized_prompt = prompt.casefold()
    present = [value for value in _FORBIDDEN_SCHEMA_TEXT if value in normalized_prompt]
    if present:
        raise ValueError(f"Compiled prompt contains schema metadata: {present}")
    if role in {"main", "scene"} and strings:
        raise ValueError(f"{role} prompt cannot contain renderable text")
    block = _render_text_block(strings)
    if strings and prompt.count(block) != 1:
        raise ValueError("Compiled image brief must contain one exact renderable-text block")
    if not strings and (_RENDER_TEXT_BEGIN in prompt or _RENDER_TEXT_END in prompt):
        raise ValueError("Compiled image brief contains an unexpected renderable-text block")


def _prompt_row(job: Path, task: dict[str, Any], *, write_trace: bool = True) -> dict[str, Any]:
    base = {
        "schema_version": IMAGE_PROMPT_SCHEMA_VERSION,
        "policy_version": IMAGE_PROMPT_POLICY_VERSION,
        "category_id": str(task.get("category_id") or ""),
        "child": str(task.get("child") or ""),
        "role": str(task.get("role") or ""),
        "role_family": str(task.get("role_family") or ""),
        "task_fingerprint": str(task.get("task_fingerprint") or ""),
        "prompt_contract_version": PROMPT_CONTRACT_VERSION,
        "renderable_text": task_renderable_text(task),
    }
    if task.get("formation_status") != "ready":
        return _blocked_prompt(base, str(task.get("formation_reason") or "ImageTask formation is blocked"))
    try:
        from .image_tasks import _task_fingerprint, _recorded_task_prompt
        prompt = _recorded_task_prompt(job, task, issued=True) or compile_task_prompt(task=task)
        if _task_fingerprint(task, compiled_prompt=prompt) != task['task_fingerprint']:
            raise ImagePromptError("Rebuild the unsent task from its current edit contract")
        sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        relative = Path("reports") / "image_prompts" / str(task["child"]) / str(task["role"]) / f"{task['task_fingerprint']}.prompt.txt"
        if write_trace:
            path = job / relative
            write_bytes_atomic(path, prompt.encode("utf-8"))
        row = {
            **base, "status": "ready", "error": "", "prompt": prompt,
            "prompt_sha256": sha, "prompt_path": relative.as_posix(),
        }
    except Exception as exc:
        row = _blocked_prompt(base, f"{type(exc).__name__}: {exc}")
    row["input_revision_id"] = input_revision_id({
        "task_fingerprint": row["task_fingerprint"], "prompt_policy": IMAGE_PROMPT_POLICY_VERSION,
    })
    row["prompt_fingerprint"] = _prompt_fingerprint(row)
    return row


def _validate_prompt_trace(job: Path, row: dict[str, Any]) -> None:
    try:
        path = resolve_job_owned_path(job, str(row["prompt_path"]))
    except ValueError as exc:
        raise ImagePromptError("ImagePromptV2 trace escapes the job directory") from exc
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != row["prompt_sha256"]:
        raise ImagePromptError("ImagePromptV2 trace is missing or changed")


def _blocked_prompt(base: dict[str, Any], error: str) -> dict[str, Any]:
    row = {
        **base, "status": "blocked", "error": error,
        "prompt": "", "prompt_sha256": "", "prompt_path": "",
    }
    row["input_revision_id"] = input_revision_id({
        "task_fingerprint": row["task_fingerprint"], "prompt_policy": IMAGE_PROMPT_POLICY_VERSION,
    })
    row["prompt_fingerprint"] = _prompt_fingerprint(row)
    return row


def _prompt_fingerprint(row: dict[str, Any]) -> str:
    return input_revision_id({
        key: value for key, value in row.items()
        if key != "prompt_fingerprint"
    })


def _prompt_failure(task: dict[str, Any], error: str) -> dict[str, Any]:
    return {
        "task": {
            "logical_task_id": logical_task_id("brief", child=task["child"], role=task["role"]),
            "input_revision_id": str(task["input_revision_id"]),
            "child": task["child"], "role": task["role"],
        },
        "failure_owner": "brief_prompt",
        "task_status": "blocked",
        "error": error,
    }


def _product_constraints(task: dict[str, Any], edit: dict[str, Any], *, targeted_edit: bool = False) -> str:
    facts = task.get("product_facts") if isinstance(task.get("product_facts"), dict) else {}
    authority = ("Original product_evidence attachments bind product facts; attachment 1 is the selected candidate to repair."
                 if targeted_edit else " ".join(str(edit.get("reference_authority") or "the role source").split()).strip())
    identity = (
        f"type={facts.get('product_type') or 'reference'}; color={facts.get('color') or 'reference'}; "
        f"sold quantity={facts.get('sold_unit_count') or 'reference'}"
    )
    identity += (". Keep the existing finish outside the requested correction" if targeted_edit else
                 ". Apply this child's finish to the variant surfaces; keep separately coloured parts as evidenced on this child. "
                 "Other finishes in demonstration references establish only the action" if facts.get("color") else
                 ". Preserve the selected product's evidenced colours and finish")
    rows = [
        f"Reference authority: {authority} Identity: {identity}.",
        _line("Category constraints", task['category_image_policy'].get('forbidden_additions') if targeted_edit else edit.get("forbid")),
    ]
    return "\n".join(row for row in rows if row)


def _source_locators(value: str) -> str:
    # Describe the photograph inside a printed inset without carrying the inset shape into the edit.
    return re.sub(r'\b(?:(?:rounded|round|circular|oval|framed|bordered)[ -]+)?(?:photo[ -])?inset\b'
                  r'(?=\s*[:,;]|\s+(?:shows?|with|of)\b)', 'detail view', value, flags=re.I)


def planned_shot(task):
    direction=task['image_direction']
    fields=(('visual_goal','Subject and action: '),('placement','Subject placement: '),
            ('supporting_view','Supporting view: '))
    return '\n'.join(label+value for key,label in fields if direction.get(key)
                     and (value:=_execution_direction(direction[key],task,field=key)))


def _execution_direction(text,task,*,field=''):
    """Project photographed subjects independently of layout, binding and print decisions."""
    from .visual_design_kit_compiler import _SOCIAL_PROOF
    from .text_evidence import extract_measurements
    role=task['role_family']
    text=product_view_direction(text)
    view=task.get('image_direction',{}).get('presentation',{})
    if role=='func' and (view.get('detail_panel') or {}).get('use') in {'locator','standalone_photo'}:
        text=re.sub(r'\b(?:(?:seller[- ]drawn|drawn|illustrated|overlaid|graphic|printed) (?:press |tap |hand )?(?:gesture|pointer|hand)|'
                    r'(?<!printed )tap (?:symbol|gesture)(?= (?:at|on|over)\b))\b', 'operation point',text,flags=re.I)
    printed=task_renderable_text(task)
    # A direction is a photographic instruction. Do not rewrite its subject
    # around conjunctions, punctuation or camera-relative lighting.
    if role=='scene' and field:
        text=re.sub(r'\b(?:use|keep|match|retain|preserve) (?:exactly )?the (?:same|source|original) '
                    r'(?:camera(?: position)?|viewpoint|framing|composition)\b(?:, | and )?', '',text,flags=re.I)
    # TEXT owns the selected words and disposal of the old caption strip.
    # A request to remove the backing or a border still belongs to the shot.
    captions=[re.escape(label)+r'(?: caption| label)?' for label in printed if label]
    if field and role in {'func','size'}:
        captions.append(r'(?:original|source) (?:captions?|headlines?|labels?)')
    if captions:
        action=r'(?:omit|delete|remove) (?:the )?(?:duplicate )?(?:'+'|'.join(captions)+r')'
        text=re.sub(r'(?:^|(?<=[.!?])\s+)'+action+r'(?:[.!?]|$)|(?:,\s*|\s+and\s+)'+action+r'(?=[.!?]|$)',
                    '',text,flags=re.I).strip()
    def usable(sentence):
        if _SOCIAL_PROOF.search(sentence):return False
        if not printed and field and role!='size' and re.search(r'\b(?:captions?|headlines?|labels?|typography|bare lines)\b',sentence,re.I):
            return bool(re.match(r'(?:remove|omit|discard|exclude)\b',sentence,re.I))
        if re.search(r'\d',sentence):
            try:values=extract_measurements(sentence)
            except ValueError:return False
            if values and (any(v['kind']=='weight_g' for v in values) or re.search(r'\b(?:load|capacity|print|label|caption)\b',sentence,re.I)):
                return {v['canonical_pair'] for v in values} <= {v['canonical_pair'] for t in printed for v in extract_measurements(t)}
        return True
    value=' '.join(s for s in re.split(r'(?<=[.!?])\s+',text.strip()) if s and usable(s))
    return unframed_direction(value) if field else value


def _joint_reference_notes(task,*,targeted_edit=False):
    references = task['generation_references']
    rows = []
    for joint in task['image_direction']['presentation'].get('matched_joints', ()):
        try:
            i = source_attachment(joint['source_id'], references, box=joint['box'])
        except AttachmentRegionMissing:
            continue
        marking = (f"First end {joint['mark']} mates with second end {joint['mark']}. Preserve the shaft on its original end" if joint.get('mark') else
                   "Keep the photographed markings at their original ends and orientations")
        layout='' if targeted_edit or not joint.get('mark') else 'only this joint detail may use a circular installation close-up. '
        rows.append(f"\nAttachment {i} at {_attachment_box(joint['box'],references[i-1])} (reference only, no printed instructions): {layout}"
                    f"{marking}; keep the visible profiles, spacing and direction marks together. Pictured action: {joint['action']}.")
    return ''.join(rows)


def _source_view(task: dict[str, Any], role: str, needs_locators: bool) -> str:
    direction = task["image_direction"]
    presentation = direction['presentation']
    if presentation['scope'] == 'detail_only':
        scope = "Keep the evidenced surfaces, physical contacts and selected endpoints together; a partial view stays partial. Reframe the intact detail within the canvas, keeping any unseen surfaces out of view."
    else:
        scope = ("Move or scale each intact product view in the planned layout. Keep the visible part count and placement, "
                 "including compartments, shelves, doors and joins, exactly as shown in that view; a partial view stays partial.")
    if role == 'scene' and presentation['scope'] == 'whole_product':
        scope += " Frame the complete evidenced silhouette with space beyond its visible extremities before allocating foreground or decor."
    if (task.get('measurement_authority') or {}).get('mode') == 'source_image':
        scope += " Measurement views may show a representative unit, not the full package quantity."
    rows = [scope]
    details = [v['location'] for v in presentation.get('visible_instances', ())
               if v['depicts'] == 'detail_of_product']
    if details and role != 'size' and not (len(details)==1 and presentation.get('detail_panel')):
        rows.append("Original detail locations before cropping: " + _source_locators("; ".join(details))
                    + ". The locations identify original evidence. Their enclosing shape, pointer and position are not "
                      "part of the sold item or action. Use ROLE's treatment of texture and instructional views.")
    if role == 'size' and task['measurement_authority'].get('mode') == 'source_image':
        locations = [v['location'] for v in presentation.get('visible_instances', [])
                     if v['depicts'] in {'independent_product','included_accessory','detail_of_product'}]
        crop=task['measurement_authority'].get('reference_crop',{})
        proposed=presentation.get('measurement_panel')
        if locations and (crop.get('source_id')==task['generation_references'][0]['source_id'] or not crop and proposed in (None,[0,0,1000,1000])):
            rows.append('Retain only these measured subjects from the original: ' + '; '.join(locations) +
                        '. All comparison subjects and their annotations are outside this selection.')
    # State carries the physical selection, including exclusions. Do not
    # reconstruct it from a vocabulary of familiar hardware or contact verbs.
    state = presentation['state']
    if role == 'scene' and not needs_locators:
        # Standalone layout between original units has no meaning for one retained unit.
        state = ' '.join(part for part in re.split(r'(?<=[.!?;])\s+', state)
                         if not re.match(r'(?:the )?(?:source|original)\s+[^.;!?]+\b(?:between|separates?|divides?)\b'
                                         r'[^.;!?]+\b(?:units|products)\b', part, re.I))
    state = _source_locators(_execution_direction(state, task))
    if state:
        rows.append("Source-visible product state/action: " + state +
                    " Keep the physical relationship. ROLE sets positions on the new canvas.")
    if role == 'scene':
        contacts = dict.fromkeys(v['contact'].strip() for v in presentation.get('visible_instances', ())
                                 if v.get('depicts') != 'staging' and isinstance(v.get('contact'),str) and v['contact'].strip())
        if contacts:
            rows.append("Retain these visible contacts: " + "; ".join(_execution_direction(c,task) for c in contacts))
    if role == 'func':
        detail=presentation.get('detail_panel') or {}
        if detail.get('use') in {'locator','standalone_photo'}:
            rows.append("Keep the evidenced physical state and visible device markings. Omit overlaid cursors. Leave concealed markings unreadable.")
        if detail.get('use')=='locator':
            for i,ref in enumerate(task['generation_references'],1):
                if ref['source_id']==detail.get('source_id') and not ref.get('detail_panel'):
                    rows.append(f"Attachment {i}, original region {detail['box']} (0-1000), locates the part. Show the actual contact within the new composition and omit surrounding seller artwork.")
    return "\n".join(row for row in rows if row)


def _copy_associations(task: dict[str, Any], *, targeted_edit: bool = False) -> str:
    rows = []
    references = task['generation_references']
    selection = (task.get('edit_contract') or {}).get('product_selection') or {}
    targets = {}
    caption_rows = []
    for index, binding in enumerate(task['display_copy_contract']['bindings'], 1):
        target = binding['target']
        if target is None:
            if task['role_family'] == 'func' and not targeted_edit and index == 1 and task['display_copy_contract'].get('title'):
                rows.append('Reserve open space above the photographs on the continuous canvas for TEXT item 1. Print it once as the page title.')
            elif task['role_family'] == 'func' and index > int(bool(task['display_copy_contract'].get('title'))):
                rows.append(f'TEXT item {index}: standalone product or use note, without a caption leader.')
            else:
                rows.append(f'TEXT item {index} is a standalone heading/note, not a label or leader for an installation step or product part.')
            continue
        if 'subject' in target:
            original=source_attachment(target['source_id'],references,box=target.get('box'),subject_locator=True)
            locator=f" at {_attachment_box(target['box'],references[original-1])}" if target.get('box') else ''
            subject=_source_locators(_execution_direction(target['subject'], task))
            rows.append(f"TEXT item {index} belongs to {subject or 'the indicated detail'} in attachment {original}{locator}.")
            if target.get('mark'):
                rows.append(f"Keep the source {target['mark']} with that exact option and retain the opposing option and mark.")
            continue
        targets.setdefault((target['source_id'], target['feature_id']), []).append((index, binding))
    if any(binding['target'] is not None for binding in task['display_copy_contract']['bindings']):
        rows.append('Keep unaffected candidate labels in place.' if targeted_edit else
                    'TEXT bindings identify the owner of each caption in the attachment. Place the bare caption next to its '
                    'visible part without a connector. Measurement spans and operating arrows follow ROLE.')
    labelled_owners = set()
    for feature_number, ((source_id, feature_id), bindings) in enumerate(targets.items(), 1):
        owned = [(number, feature) for number, ref in enumerate(references, 1)
                 if ref.get('source_id') == source_id
                 for feature in ref.get('visible_evidence', []) if feature['feature_id'] == feature_id]
        if not owned:
            raise ValueError('Authored copy target is absent from the actual generation attachments')
        number, feature = owned[0]
        labelled_owners.add((source_id, feature['object_id']))
        if task['role_family'] == 'func':
            selected_facts = {i: fact for i, fact in enumerate(feature['physical_facts'])
                              if any(f'physical:{source_id}:{feature_id}:{i}' in b['evidence_ids'] for _, b in bindings)}
            rows.append(f"F{feature_number}: attachment {number} ({source_id}), object {feature['object_id']}, feature {feature_id}. "
                        'Caption evidence only (original 0-based indices): ' + json.dumps(selected_facts, ensure_ascii=False, separators=(',', ':')))
            for index, binding in bindings:
                selected = [i for i in range(len(feature['physical_facts']))
                            if f'physical:{source_id}:{feature_id}:{i}' in binding['evidence_ids']]
                caption_rows.append([index, f'F{feature_number}', selected or None])
        else:
            indices = [index for index, _ in bindings]
            subject = f'item {indices[0]} targets' if len(indices) == 1 else 'items ' + ', '.join(map(str, indices)) + ' target'
            rows.append(f"TEXT {subject} attachment {number} ({source_id}), object {feature['object_id']}, feature {feature_id}. "
                        'Source-visible physical facts: ' + '; '.join(dict.fromkeys(feature['physical_facts'])))
    if caption_rows:
        rows.append('Caption bindings [TEXT item, feature, fact indices; null = caption wording]: ' +
                    json.dumps(caption_rows, ensure_ascii=False, separators=(',', ':')))
    if (targets and task['role_family'] == 'func' and not targeted_edit
            and selection.get('source_id') == references[0].get('source_id') and len(selection.get('selected', [])) > 1):
        unlabelled = [t['object_id'] for t in selection.get('selected', [])
                      if t['object_id'] in {f['object_id'] for f in references[0].get('visible_evidence', [])}
                      and (selection.get('source_id'), t['object_id']) not in labelled_owners]
        if unlabelled:
            rows.append('Selected instances without authored physical captions: ' + json.dumps(unlabelled) +
                        '. Retain their display without duplicating another instance\'s caption.')
    return '\n' + '\n'.join(rows) if rows else ''


def _child_art_direction(
    direction: dict[str, Any],
    role: str,
    *,
    main_policy: str = "",
    environment_mode: str,
    targeted_edit: bool = False,
) -> str:
    if targeted_edit:
        return ("Preserve the selected candidate's lighting, exposure, background, staging, typography and layout except where "
                "the requested correction explicitly requires a change. The following style values constrain that correction; "
                "they do not authorize restyling other areas.")
    photo = direction['photography_direction']
    lighting = "follow the scene lighting in ROLE" if photo['lighting']=='role' else 'lighting = '+photo['lighting']
    rows = [f"Photography for editable surroundings: {lighting}; exposure = {photo['exposure']}. "
            "Keep the product's edit-base light direction, exposure, clarity and source-visible material detail."]
    if environment_mode == 'designed_environment' and not (role == 'main' and main_policy == 'white_background'):
        rows.append("Lay out the target photograph first: position and uniformly scale the intact subject to give the planned "
                    "negative space, sightline and use context a visible place. Original room coordinates locate source evidence only.")
    if role == "main" and main_policy == "white_background":
        rows += [
            "Main image requires a white external background. Keep room furniture outside the product off the canvas. "
            "Present the complete sold product."
        ]
    elif environment_mode == 'graphic_canvas':
        rows.append("Use a plain technical canvas, without a complete indoor/outdoor setting or inherited source graphic framing. "
                    "Localized installation context is allowed only for the planned action with physical evidence in REFERENCE, not future use. "
                    "Exposed hardware stays exposed unless that action requires installation." if role == 'func' else
                    "Use a technical canvas without a full indoor or outdoor setting or inherited source graphic framing. "
                    "Retain only the immediate physical context needed to show the approved contact or action. "
                    "Displaying exposed hardware does not authorize depicting it already installed or in use.")
    elif environment_mode == 'source_setting':
        rows.append("Retain the planned installation, action or placement settings. Keep distinct locations when they demonstrate different uses. A location photograph can itself be the subject; keep its original product presence or absence. Use ROLE for the new placement and framing.")
    return "\n".join(row for row in rows if row)


def _presentation_system(direction: dict[str, Any], *, role: str, has_measurements: bool, has_title: bool, has_labels: bool, targeted_edit: bool = False) -> str:
    """Use this child's swatches as a palette. Only the shot plan assigns colors to objects."""
    rows = []
    if not targeted_edit and direction['palette_direction']:
        colors = sorted({color for parts in direction['palette_direction'].values() for color in parts.values()})
        rows.append("Palette references for this child's editable setting: " + ", ".join(colors) +
                    ". ROLE assigns the colors to specific objects, including neutrals and accents. Keep that distribution under the planned light.")
    if role in {"func", "size"}:
        photo_edges = ("Use straight joins or open edges for the planned photographs. Fill rounded corners and card shadows with the surrounding canvas. "
                       "Keep curved hardware, contacts and motion arrows intact.")
        rows += [
            "Typography: " + "; ".join(f"{key} = {unframed_direction(value)}" for key, value in sorted(direction["typography_direction"].items())
                if (key == 'title_style' and has_title) or (key == 'body_style' and has_labels)
                or (key == 'numeric_style' and has_measurements) or (key == 'font_family' and (has_title or has_labels or has_measurements))) if has_title or has_labels or has_measurements else '',
            "Graphic roles: " + "; ".join(f"{key} = {unframed_direction(value)}" for key, value in sorted(direction["graphic_direction"].items())
                if key == 'text_color' or key in {'line_color','line_style'} and (has_measurements or role == 'size'))
            + (". For a wording edit, change only the selected caption. Keep photographs and captions outside the requested change intact."
               if targeted_edit else (". Set lettering in text_color directly on the surrounding photograph or canvas. " if has_title or has_labels or has_measurements else ". ") + photo_edges),
            UNFRAMED_TEXT if not targeted_edit and (has_title or has_labels or has_measurements) else '',
        ]
    return "\n".join(row for row in rows if row)


def _compact_token_direction(value: Any) -> str:
    """Normalize one Gemini design field without changing its meaning."""
    text = " ".join(str(value or "").split()).strip().rstrip(".")
    if not text:
        return ""
    return text


def _measurement_content(value: Any, references: list[dict[str, Any]], *, authored_text: list[str] = (), source_diagram=False, targeted_edit=False) -> str:
    if value.get('mode')=='product_statement':
        rows=[]
        for row in value['measurement_groups']:
            label=f"TEXT item {authored_text.index(row['render_text'])+1}" if row['render_text'] in authored_text else row['render_text']
            rows.append(f"{row['measured_part']} / {row['axis']}: {label}")
        diagram=value.get('annotation_mode')=='declared_diagram'
        if targeted_edit:
            return ('Declared axes: ' if diagram else 'Text-only specifications: ')+'; '.join(rows)
        return (('These are declared product statements with schematic dimension arrows, not calibrated image measurements. '
                 'Use only the declared axes and exact labels; leaders indicate the visible owning product extent, never a pixel-derived scale or hidden endpoint. No rulers, inferred quantities or added geometry. '
                 if diagram else 'These are text-only product statements from bound same-child attributes, not measurements observed on any attachment. '
                 'Render their exact declared labels with units and qualifiers as standalone text; no dimension arrows, rulers, calibrated endpoints or values inferred from pixels. ')
            +'Do not distribute a listing-level specification to every visible instance or invent per-item/assembled conditions. IDs are not visible text. '+ '; '.join(rows))
    rows = []
    load_marks = set()
    from .text_evidence import extract_measurements, measurement_qualifiers
    groups = value.get('measurement_groups', [])
    ranges = {}
    for group in groups if source_diagram else ():
        label = group['measured_part']
        if (group.get('measurement_role') == 'dimension' and group.get('source_box') and not group.get('fact_value_evidence')
                and 'range' in measurement_qualifiers(label)):
            key = (group['source_id'], tuple(group['source_box']), label)
            ranges.setdefault(key,set()).add(group['canonical_value'])
    complete_ranges = {key for key,selected in ranges.items() if len(selected) == 2
                       and selected == {m['canonical_pair'] for m in extract_measurements(key[2])}}
    rendered_ranges = set()
    for row in groups:
        attachment = measurement_attachment(row, references)
        key = (row.get('source_id'), tuple(row.get('source_box') or ()), row['measured_part'])
        if key in complete_ranges:
            if key not in rendered_ranges:
                rows.append(f"{attachment} | {_attachment_box(row['source_box'],references[attachment-1])} | complete range | {key[2]}")
                rendered_ranges.add(key)
            continue
        if row.get('measurement_role')=='printed_weight':
            rows.append(f"Keep the visible weight marking {row['render_text']} at its own subject in attachment {attachment}, without adding a load scope or dimension arrow.")
            continue
        if row.get('measurement_role') == 'load_capacity':
            limit = row['measured_part'] if extract_measurements(row['measured_part']) else f"{row['measured_part']}: {row['render_text']}"
            identity = (attachment, tuple(row.get('source_box') or ()), re.sub(r'\s*([:\-])\s*', r'\1', limit.casefold()).strip())
            if identity not in load_marks:
                load_marks.add(identity)
                location = (f" at {row['located_subject']} {_attachment_box(row['source_box'],references[attachment-1])}"
                            if row.get('located_subject') else "")
                rows.append(f"Printed load limit on attachment {attachment}{location}: {limit}." +
                            ("" if targeted_edit else " Render this selected load limit with its full scope and unit. No arrow."))
            continue
        box = row.get('source_box')
        if box:
            box = _attachment_box(box, references[attachment-1])
        part,reading=row['measured_part'],row['render_text']
        # An already numbered inscription is its own display value. Keep
        # corrections, separate axes and scoped facts explicit.
        values=extract_measurements(part) if reading in part else []
        single=len(values)==1 and values[0]['raw_text']==reading and not row.get('fact_value_evidence')
        label=part if single else f"{part} / {row['axis'] or 'as drawn'}: {reading}"
        rows.append(f"{attachment} | {box or 'unlocated'} | {label}")
    if targeted_edit:
        annotations=value.get('source_annotations') or {}
        facts=rows+list(annotations.get('dimension_hints',()))+list(annotations.get('load_labels',()))
        return "Measurement evidence for the requested correction only. Preserve the existing endpoints and units.\n" + '\n'.join(dict.fromkeys(facts))
    if source_diagram:
        original = value.get('source_annotations', {})
        notes = [MEASUREMENT_PRECEDENCE] if value.get('optional_source_marks') else [MEASUREMENT_PRECEDENCE, SOURCE_ANNOTATION_RULE]
        notes.append("Keep each object and its own measured endpoints together. When showing an opening and the product, label each separately with only its own width, height and depth. Keep a floor endpoint even if partly hidden.")
        if original:
            if original.get('title_spans'):
                notes.append("For an existing span on the same subject and axis use its title value: "
                             + "; ".join(original['title_spans']) + ". Do not add a missing span or assign an unlabeled part by proximity.")
            notes.append(f"Read original attachment {measurement_attachment(original, references)}. "
                         "OCR readings are location hints only. Keep a reading only where it matches the visible product annotation.")
            if original['dimension_hints']:notes.append("Original labels within the selected diagram: " + ", ".join(original['dimension_hints']) + ".")
            if original['load_labels']:notes.append("Printed load markings: " + "; ".join(original['load_labels']) + ".")
            if hints := original.get('panel_weight_hints'):
                notes.append("Read the selected product's visible weight symbol on this attachment. Its OCR block reads "
                             + "; ".join(hints) + ". Copy each visible occurrence to its own original part. Equal values on separate surfaces stay separate. Ignore repetitions caused by overlapping reads and marks outside the selected product. Preserve the printed units and meaning.")
            for mark in original.get('printed_weights',[]):
                attachment = measurement_attachment({'source_id':original['source_id'],'source_box':mark['box']},references)
                part=mark.get('part') or 'the marked surface'
                notes.append(f"Standalone product marking on attachment {attachment}, {_attachment_box(mark['box'],references[attachment-1])}: {mark['text']}. Keep it at {part} as plain text, without a badge or inferred load scope.")
            if region := original.get('printed_weight_region'):
                attachment = measurement_attachment({'source_id':original['source_id'],'source_box':region},references)
                notes.append(f"Read the printed digits and unit at {_attachment_box(region,references[attachment-1])} on attachment {attachment}. Keep the inscription without its decorative frame or inferred load scope.")
        if value.get('reference_crop'):
            crop = value['reference_crop']
            number = measurement_attachment({'source_id':crop['source_id'],'measurement_panel':crop['box']},references)
            notes.append(f"Use only the selected variant marks in attachment {number}; preserve the product photograph in attachment 1. "
                         "Comparison columns and human scale figures are not product measurements.")
        if not value.get('optional_source_marks'):
            notes.append("Keep every clearly legible measurement and load marking for the selected product even when the layout goal mentions only a subset.")
        if rows:notes.append("Attachment | region (0–1000 within sent image) | part / axis: inscription. Preserve each span's endpoints and both bounds of a range.\n" + '\n'.join(rows))
        return ' '.join(dict.fromkeys(notes))
    return ('For any displayed measurement use its evidenced object and endpoints; equal values can mark distinct spans. '
            'Written limits need no arrow. Verify OCR against the edit original; apply a verified title correction only to its corresponding span. IDs are not visible text. '
            + '; '.join(rows))


def _attachment_box(box, reference):
    crop = reference.get('measurement_panel') or reference.get('detail_panel')
    if not crop:
        return box
    return [max(0,min(1000,round(1000*(v-crop[i%2])/(crop[i%2+2]-crop[i%2])))) for i,v in enumerate(box)]


def _line(label: str, values: Any) -> str:
    rows = values if isinstance(values, list) else [] if values in (None, "") else [values]
    text = "; ".join(
        " ".join(str(value or "").split()).rstrip(" .;:")
        for value in rows if str(value or "").strip()
    )
    return f"{label}: {text}." if text else ""


def _render_text_block(values: list[str]) -> str:
    return "\n".join((_RENDER_TEXT_BEGIN, *values, _RENDER_TEXT_END))
