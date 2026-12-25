from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .io import local_read_issue, write_bytes_atomic, write_jsonl
from .plugin import ProductPlugin
from .paths import resolve_job_owned_path
from .status import input_revision_id, logical_task_id


PROMPT_CONTRACT_VERSION = "single-design-v1"
IMAGE_PROMPT_SCHEMA_VERSION = "image-prompt-v2"
IMAGE_PROMPT_POLICY_VERSION = "local-purpose-v1"
IMAGE_PROMPT_ARTIFACT = "image_prompts_v2.jsonl"
_PROMPT_ROW_FIELDS = {"schema_version", "policy_version", "category_id", "child", "role", "role_family", "task_fingerprint", "prompt_contract_version", "status", "error", "prompt", "prompt_sha256", "prompt_path", "input_revision_id", "prompt_fingerprint"}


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
    """Refresh local task and prompt for an explicitly requested image revision."""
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
        from .visual_design_kit import read_visual_design_kits
        try:
            tasks = read_image_tasks(job_dir,category_id=plugin.category_id,task_keys=task_keys)['tasks']
            kits = read_visual_design_kits(job_dir,plugin=plugin,children=children)['children']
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

            kit = kits.get(child) or {}
            ids={kit.get('style_input',{}).get('source_id')}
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
        assert_prompt_contract(str(row["prompt"]))
    if row.get("prompt_fingerprint") != _prompt_fingerprint(row):
        raise ImagePromptError("ImagePromptV2 content changed")



def _direction(task):
    family=task['role_family']
    view=task['image_direction']
    if family=='main':
        setting=('in a believable product-first bedroom lifestyle setting, with the frame clearly visible'
            if task['category_image_policy']['main_image_policy']=='product_first_lifestyle'
            else 'isolated on pure white, without props that imply extra contents')
        return 'Main listing photo. Show the complete product in the sold quantity '+setting+'.'
    if family=='scene':
        framing=view.get('framing')
        if framing=='separate':
            return ('Parts overview. Keep the items laid out separately as shown, including visible hardware. '
                    'Preserve their relationships and the unassembled state of loose parts. Do not assemble them into a finished product.')
        if framing=='close' or view['extent']=='detail':
            return ('Photographic detail. Keep this close-up tightly framed on the same visible parts, '
                    'surfaces and connections. Preserve the original viewing angle and assembly state.')
        if framing=='open_structure':
            return ('Photographic view of the exposed structure. Keep the open spaces and supports visible '
                    'as in the original. Do not cover them with accessories or furnishings.')
        return ('Photographic view. Keep the original subject, viewpoint, assembly state and use visible. '
                'Restyle the room and furnishings freely. Mirrors should reflect the space opposite them, '
                'visually distinct from the wall behind them. Preserve any built-in displays and controls '
                'at their original scale without inventing readings.')
    if family=='size':
        authority=task['measurement_authority']
        if authority.get('annotation_mode')=='text_only':
            return 'Dimension image. Keep the original product view and use the authorized text labels.'
        axes=view.get('overall_axes')
        guide=(' Matching overall spans, for orientation only: '+json.dumps(axes,sort_keys=True)+'.') if axes else ''
        return ('Dimension image. Edit the existing diagram in place. Keep the item, its perspective and its '
                'dimension lines together as one drawing. Preserve the entire path from each measured edge '
                'to its label, including both extension lines. Keep the background clear behind the diagram. '
                'Restyle type, strokes and colors. Keep units, loads and repeated values on their original parts. '
                'Leave standalone labels standalone. Omit scale figures and their labels.' + guide)
    if view.get('split_subject'):
        directions=['Feature image. Design a new illustrated setup guide around the complete product in attachment 1. '
                    'Integrate the actions from the detail photographs. Create your own composition, scale, visual '
                    'hierarchy and original captions from the photographs.']
    else:
        directions=['Feature image. Design around the specific feature, demonstration or comparison shown. '
                    'Connect any detail or effect to the part that produces it. Choose the layout and emphasis.']
    cues=view['cues']
    if cues:
        directions.append('Source clues, not required copy. Ignore decorative text and slogans. '+json.dumps(cues,ensure_ascii=False))
    if view['features']:directions.append('Visible feature groups: '+json.dumps(view['features'],ensure_ascii=False))
    context=' '.join(cues+view['features'])
    if re.search(r'\b(?:mount(?:ed|ing)?|recessed|wall installation)\b',context,re.I):
        directions.append('Use the original detail view to show how much of the body sits inside or projects '
                          'from the supporting surface. Distinguish the body from projecting trim or doors.')
    if view.get('setup'):
        directions.append('Preserve the sequence and show each action at its real point of contact. '
                          'If arrows help, follow the movement of each part toward the joint or target.')
    if re.search(r'\b(?:anti[- ]?tip|anchor\w*|comparison|versus)\b',context,re.I):
        directions.append('Keep both visible states, the effects shown and any hardware detail. Describe only what is visible on each side.')
        if re.search(r'\banti[- ]?tip\b',context,re.I):
            directions.append('Show the tilted and secured states where pictured. An unseen back gives no evidence of missing hardware.')
    return ' '.join(directions)


def _measurements(authority, view):
    labels=[]
    local=view.get('position_only',()) if authority.get('mode')=='source_image' else ()
    for mark in authority['measurement_groups']:
        label=mark['render_text']
        if mark.get('fact_value_evidence'):
            label=f"{mark['measured_part']} corrected to {label}"
        elif mark.get('axis') and mark['axis'].lower() not in label.lower():
            label=mark['axis']+' '+label
        elif label in local:
            continue
        if label not in labels:labels.append(label)
    note=' Original readings for orientation: '+', '.join(labels)+'.' if labels else ''
    if local:
        note+=(' For unnamed product spans keep the original value and unit in place, with no new name or '
               'summary entry. Locate them by these readings, ignoring any on scale figures: '+', '.join(local)+'.')
    if authority.get('mode')=='product_statement':note=' Declared measurements: '+', '.join(labels)+'.'
    if authority.get('annotation_mode')=='text_only':
        note+=' These are declared values. Use plain labels without measurement lines or endpoints.'
    return note


def compile_task_prompt(*,task:dict[str,Any],targeted_edit:bool=False,revision_goal:str='')->str:
    if task.get('formation_status')!='ready':raise ImagePromptError('Cannot compile a blocked task')
    family=task['role_family']
    facts=task['product_facts']
    goal=_direction(task)
    source='Edit the attached original for this exact variant.'
    style=('Shared presentation only. Use the palette on surroundings and graphic accents. '
           'Any item descriptions in this note are non-authoritative. '+task['family_art_direction']['style'])
    text='No added text or graphics. Keep the product’s own controls and markings.'
    if family=='size':
        text='Use concise US English for dimensions and fit only. Keep the original units and conditions.'
    elif family=='func':
        view=task['image_direction']
        if view.get('split_subject') and not targeted_edit:
            source=('Attachment 1 shows the product to demonstrate. The other photographs supply details. '
                    'Identify actual operations from the visible parts and points of contact. A finished or staged '
                    'view is context only. Design freely around the subject, independent of the source layout.')
        text=('Write and typeset your own concise US English instructions on the image to help a buyer follow the visible actions. '
              'Look at what the hands and parts are doing. Keep each instruction with the action it explains. '
              'Distinguish an action in progress from a view of the finished item or its setting. '
              'Choose which views benefit from words and how to arrange the copy. A self-explanatory view can stand on its own. '
              if view.get('setup') else
              'Choose natural US English wording and how much copy helps this view. Let the image speak where clear. ')
        text+=('Use only supported claims for the specific part shown, with their original conditions. '
               'Explain its purpose without promising an outcome or inferring extra benefits from appearance.')
    if targeted_edit:
        goal='Repair attachment 1 only as requested. Preserve everything outside the correction. '+revision_goal.strip()
        source='Attachment 2 is the original product evidence for the requested correction.'
        style='Keep the existing design outside the correction.'
        text='Preserve existing text except where the requested correction applies.'
    elif revision_goal.strip():
        goal+=' Requested revision: '+revision_goal.strip()
    scope=('The attached original and catalog facts govern the product, overriding any styling suggestions. '
           'Keep its finish, proportions, construction and configuration. Remove marketplace names, logos, endorsements and watermarks. ')
    if not facts.get('target brand'):scope+='Keep the design unbranded. '
    scope+='Applicable product facts: '+json.dumps(facts,ensure_ascii=False,sort_keys=True)+'.'
    if not facts.get('measurement scope') or task['measurement_authority'].get('mode')=='product_statement':
        scope+=_measurements(task['measurement_authority'],task['image_direction'])
    return '\n'.join((f'IMAGE EDIT BRIEF {PROMPT_CONTRACT_VERSION}','[ROLE]',goal,'[STYLE]',style,'[REFERENCE]',source,scope,
                      '[TEXT]',text,'[OUTPUT]','One finished square 1:1 marketplace image.'))


def assert_prompt_contract(prompt: str) -> None:
    required = (
        f"IMAGE EDIT BRIEF {PROMPT_CONTRACT_VERSION}", "[ROLE]", "[REFERENCE]",
        "[STYLE]", "[TEXT]", "[OUTPUT]",
    )
    missing = [value for value in required if value not in prompt]
    if missing:
        raise ValueError(f"Compiled image brief is incomplete: {missing}")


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
    }
    def finish(status, error='', prompt='', digest='', relative=''):
        row={**base, 'status':status, 'error':error, 'prompt':prompt, 'prompt_sha256':digest, 'prompt_path':relative,
             'input_revision_id':input_revision_id({'task_fingerprint':base['task_fingerprint'],'prompt_policy':IMAGE_PROMPT_POLICY_VERSION})}
        row['prompt_fingerprint']=_prompt_fingerprint(row)
        return row
    if task.get("formation_status") != "ready":
        return finish('blocked', str(task.get("formation_reason") or "ImageTask formation is blocked"))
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
        return finish('ready', '', prompt, sha, relative.as_posix())
    except Exception as exc:
        return finish('blocked', f"{type(exc).__name__}: {exc}")


def _validate_prompt_trace(job: Path, row: dict[str, Any]) -> None:
    try:
        path = resolve_job_owned_path(job, str(row["prompt_path"]))
    except ValueError as exc:
        raise ImagePromptError("ImagePromptV2 trace escapes the job directory") from exc
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != row["prompt_sha256"]:
        raise ImagePromptError("ImagePromptV2 trace is missing or changed")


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
