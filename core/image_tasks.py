from __future__ import annotations

from pathlib import Path
from typing import Any

from .final_source_intents import selected_task_source_intents
from .image_prompt_compiler import PROMPT_CONTRACT_VERSION, compile_task_prompt
from .image_reference_context import validate_reference_set, source_reference, reference_semantics, has_visible_product_evidence, guide_references
from .image_task_inputs import execution_profile, task_specs, task_facts, local_purpose
from .io import file_sha256,read_json, read_image_inventory, write_jsonl
from .plugin import ProductPlugin
from .product_family import read_product_family, fact_resolutions
from .required_role_policy import compiled_image_policy, required_role_policy
from .measurement_sources import diagram_context, measurement_authority
from .run_scope import read_run_scope
from .status import input_revision_id, logical_task_id
from .visual_design_kit import read_visual_design_kits, style_input, _source_manifest, compact_product_claims, VisualDesignKitError
from .design_reference_library import brand_design_brief


IMAGE_TASK_SCHEMA_VERSION = "image-task-v13"
IMAGE_TASK_POLICY_VERSION = "child-style-source-purpose-v1"
IMAGE_TASK_ARTIFACT = "image_tasks_v13.jsonl"
_TASK_BASE_FIELDS = {"schema_version", "policy_version", "category_id", "child", "role", "role_family", "logical_task_id", "output_dir", "prompt_contract_version", "category_image_policy", "formation_status", "formation_reason", "source_path", "source_sha256", "task_fingerprint", "input_revision_id"}
_TASK_READY_FIELDS = _TASK_BASE_FIELDS | {"family_design_id", "family_art_direction", "source_intent_revision_id", "source_index", "generation_references", "edit_base_sha256", "reference_mode", "product_facts", "measurement_authority", "image_direction", "execution_profile"}
_TASK_BLOCKED_FIELDS = _TASK_BASE_FIELDS | {"formation_reason_code", "formation_failure_owner"}


class ImageTaskError(RuntimeError):
    pass


def build_image_tasks(
    *, job_dir: str | Path, plugin: ProductPlugin, workers: int = 0,
    include_optional: bool = False, work_children: tuple[str, ...] = (),
) -> dict[str, Any]:
    del workers
    job = Path(job_dir).resolve()
    require_settled_image_projection(job)
    from .run_scope import execution_children
    selected=execution_children(job,work_children)
    rows = _expected_rows(job, plugin, include_optional=include_optional,selected_children=selected if work_children else None)
    for row in rows:
        validate_image_task(row, job=job)
    write_jsonl(job/'reports'/IMAGE_TASK_ARTIFACT, rows, replace_children=selected if work_children else None, activation=True)
    failures = [_task_failure(row, job) for row in rows if row["formation_status"] == "blocked"]
    scope = read_run_scope(job)
    coverage = executable_coverage(rows, list(scope["selected_children"]), required_role_policy(plugin).counts)
    return {
        "schema_version": IMAGE_TASK_SCHEMA_VERSION,
        "tasks": rows,
        "failures": failures,
        "executable_coverage": coverage,
    }


def require_settled_image_projection(job,*,active=None):
    from .io import read_json
    for path in (Path(job)/'reports/image_contract_reprojection').glob('*/decision.json'):
        record=read_json(path)
        if (record.get('schema')!='image-contract-projection-v1' or record.get('status') not in {'prepared','completed','cancelled'}
                or input_revision_id({'decision_id':record['decision_id']})!=path.parent.name):
            raise ImageTaskError('Invalid image contract projection decision; explicit reconciliation required')
        if record['status']=='prepared' and path.parent.name!=active:
            raise ImageTaskError('Unfinished image contract projection; resume the same explicit decision')


def resume_image_contract_projection(job_dir,plugin):
    """Normal local continuation; changed inputs safely cancel only owned writes."""
    from .io import read_json,write_json,file_sha256,write_bytes_atomic,utc_now
    job=Path(job_dir).resolve()
    from .image_prompt_compiler import IMAGE_PROMPT_ARTIFACT
    from .final_source_intents import FinalSourceIntentError
    paths={'tasks':job/'reports'/IMAGE_TASK_ARTIFACT,'prompts':job/'reports'/IMAGE_PROMPT_ARTIFACT}
    for path in (job/'reports/image_contract_reprojection').glob('*/decision.json'):
        record=read_json(path)
        if record.get('status')!='prepared':continue
        try:
            reproject_image_contracts(job,plugin,record['proof']['request'],apply=True,
                proposal_sha256=input_revision_id(record['proof']),decision_id=record['decision_id'],reason=record['reason'])
        except (ValueError,FinalSourceIntentError) as exc:
            if not isinstance(exc,FinalSourceIntentError) and str(exc)!='Projection inputs changed':raise
            # Verify every before/after image before touching either canonical file.
            before={kind:(path.parent/('before.'+kind)).read_bytes() for kind in paths}
            import hashlib
            for kind,target in paths.items():
                expected=record['proof']['request'][kind+'_sha256']
                if hashlib.sha256(before[kind]).hexdigest()!=expected or file_sha256(target) not in {expected,record['after'][kind]}:
                    raise ImageTaskError('Projection has unrelated later writes; only this transaction remains pending')
            for kind,target in paths.items():
                if file_sha256(target)!=record['proof']['request'][kind+'_sha256']:write_bytes_atomic(target,before[kind])
            write_json(path,{**record,'status':'cancelled','reason_for_cancellation':'Current inputs changed; before-images restored without overwriting unrelated work','cancelled_at':utc_now()}, activation=True)


def reproject_image_contracts(job_dir,plugin,request,*,apply=False,proposal_sha256='',decision_id='',reason=''):
    """Rebuild derived contracts with current owners; never interpret old staging permissions."""
    import json,re,hashlib,os
    from .io import file_sha256,read_json,write_json,write_bytes_atomic,utc_now
    from .status import job_run_lock
    from .visual_design_kit import require_current_plan_contract
    from .image_prompt_compiler import compile_image_prompts,IMAGE_PROMPT_ARTIFACT
    job=Path(job_dir).resolve();paths={'tasks':job/'reports'/IMAGE_TASK_ARTIFACT,'prompts':job/'reports'/IMAGE_PROMPT_ARTIFACT}
    if not isinstance(request,dict) or set(request)!={'tasks_sha256','prompts_sha256'} or any(not re.fullmatch('[0-9a-f]{64}',str(v)) for v in request.values()):
        raise ValueError('Explicit original task/prompt SHA values required')
    differences=[] if not apply else None
    def prepare(originals,active=None):
        require_current_plan_contract(job,active_projection=active)
        for kind,data in originals.items():
            if hashlib.sha256(data).hexdigest()!=request[kind+'_sha256']:raise ValueError('Original projection bytes changed')
        old=[json.loads(line) for line in originals['tasks'].decode('utf-8-sig').splitlines() if line.strip()]
        prior={(r['child'],r['role']):r for r in old}
        tasks=_expected_rows(job,plugin,include_optional=True,prior_rows=prior,issued_comparisons=differences)
        if len(old)!=len(tasks) or {(r['child'],r['role']) for r in old}!={(r['child'],r['role']) for r in tasks}:
            raise ValueError('Reprojection cannot add/drop frozen roles; resolve the current plan inventory first')
        for task in tasks:validate_image_task(task, job=job)
        prompts=compile_image_prompts(job,tasks)
        proof={'request':request,'tasks':input_revision_id(tasks),'prompts':input_revision_id(prompts)}
        after={k:hashlib.sha256(''.join(json.dumps(r,ensure_ascii=False,sort_keys=True)+'\n' for r in rows).replace('\n',os.linesep).encode('utf-8')).hexdigest()
            for k,rows in (('tasks',tasks),('prompts',prompts))}
        return tasks,prompts,proof,input_revision_id(proof),after
    if not apply:
        rows,_,_,digest,_=prepare({k:p.read_bytes() for k,p in paths.items()})
        return {'status':'preview','proposal_sha256':digest,'role_count':len(rows),'issued_comparisons':differences,
            'ready_count':sum(t['formation_status']=='ready' for t in rows),'requests_sent':0,'quality_changed':False}
    if (not isinstance(decision_id,str) or not 1<=len(decision_id.strip())<=128
            or not isinstance(reason,str) or not 1<=len(reason.strip())<=2000
            or not isinstance(proposal_sha256,str) or not re.fullmatch('[0-9a-f]{64}',proposal_sha256)):
        raise ValueError('Reprojection needs preview SHA, decision ID and reason')
    identity=input_revision_id({'decision_id':decision_id});directory=job/'reports/image_contract_reprojection'/identity;event_path=directory/'decision.json'
    with job_run_lock(job):
        fingerprint=input_revision_id({'request':request,'proposal_sha256':proposal_sha256,'reason':reason})
        prior=read_json(event_path) if event_path.is_file() else None
        if prior:
            if prior.get('request_fingerprint')!=fingerprint:raise ValueError('Projection decision ID reused')
            if prior['status']=='completed':return {**prior['result'],'status':'already_applied','currentness_not_reasserted':True}
            if prior['status']=='cancelled':raise ValueError('Cancelled projection needs a new decision')
        originals={k:(directory/('before.'+k)).read_bytes() if prior else p.read_bytes() for k,p in paths.items()}
        tasks,prompts,proof,digest,after=prepare(originals,identity)
        if digest!=proposal_sha256 or prior and prior['proof']!=proof:raise ValueError('Projection inputs changed')
        for kind,path in paths.items():
            if file_sha256(path) not in {request[kind+'_sha256'],after[kind]}:raise ValueError('Projection cannot overwrite unrelated canonical changes')
        if not prior:
            for kind,data in originals.items():
                backup=directory/('before.'+kind)
                if backup.is_file() and backup.read_bytes()!=data:raise ValueError('Projection backup conflict')
                if not backup.is_file():write_bytes_atomic(backup,data)
            prior={'schema':'image-contract-projection-v1','status':'prepared','proof':proof,'after':after,'request_fingerprint':fingerprint,'decision_id':decision_id,'reason':reason,'prepared_at':utc_now()}
            write_json(event_path,prior, activation=True)
        if file_sha256(paths['tasks'])!=after['tasks']:write_jsonl(paths['tasks'],tasks, activation=True)
        if file_sha256(paths['prompts'])!=after['prompts']:compile_image_prompts(job,tasks,write=True)
        if any(file_sha256(p)!=after[k] for k,p in paths.items()):raise ValueError('Committed projection differs from preview')
        result={'status':'applied','requests_sent':0,'quality_changed':False,'role_count':len(tasks),
            'backup_tasks':(directory/'before.tasks').relative_to(job).as_posix(),'backup_prompts':(directory/'before.prompts').relative_to(job).as_posix()}
        write_json(event_path,{**prior,'status':'completed','result':result,'completed_at':utc_now()}, activation=True);return result


def read_image_tasks(job_dir: str | Path, *, category_id: str = "", children=None, task_keys=None, missing_ok=False) -> dict[str, Any]:
    require_settled_image_projection(job_dir)
    path = Path(job_dir) / "reports" / IMAGE_TASK_ARTIFACT
    if not path.is_file():
        if missing_ok:
            return {"schema_version":IMAGE_TASK_SCHEMA_VERSION, "task_count":0, "tasks":[], "issues":[], "failures":[]}
        raise ImageTaskError(f"ImageTask is missing: {path}")
    rows, issues = read_image_inventory(path, lambda row: validate_image_task(row, job=Path(job_dir)),
                                        category_id=category_id, children=children, task_keys=task_keys)
    return {"schema_version": IMAGE_TASK_SCHEMA_VERSION, "task_count": len(rows), "tasks": rows, "issues": issues,
            "failures": [_task_failure(row, Path(job_dir)) for row in rows if row['formation_status'] == 'blocked']}


def image_tasks_current(
    job_dir: str | Path, plugin: ProductPlugin, limit: int = 0,
    *, include_optional: bool = False, task_keys: set[tuple[str,str]] | None = None, source_keys=None,
) -> bool:
    del limit
    try:
        actual = read_image_tasks(job_dir, category_id=plugin.category_id, task_keys=task_keys)["tasks"]
        expected = _expected_rows(Path(job_dir).resolve(), plugin, include_optional=include_optional,
                                  selected_children={key[0] for key in task_keys} if task_keys is not None else None,
                                  task_keys=task_keys, source_keys=source_keys, prior_rows={(t['child'],t['role']):t for t in actual})
        if task_keys is not None:
            actual = [row for row in actual if (row['child'],row['role']) in task_keys]
            expected = [row for row in expected if (row['child'],row['role']) in task_keys]
        # Candidate reuse is semantic; artifact currentness also refreshes paths and approvals.
        return {
            (row["child"], row["role"]): row for row in actual
        } == {
            (row["child"], row["role"]): row for row in expected
        }
    except OSError:
        raise
    except (ValueError,RuntimeError,KeyError,TypeError) as exc:
        from .io import local_read_issue
        if local_read_issue(exc):raise OSError(local_read_issue(exc)) from exc
        return False


def role_prefix(role: Any) -> str:
    value = str(role or "").split("_", 1)[0]
    return value if value in {"main", "scene", "func", "size"} else ""


def validate_task_inventory(tasks: list[dict[str, Any]], expected_children: list[str], required: dict[str, int]) -> None:
    expected = set(map(str, expected_children))
    seen: set[tuple[str, str]] = set()
    for task in tasks:
        key = (str(task.get("child") or ""), str(task.get("role") or ""))
        if key in seen or key[0] not in expected or role_prefix(key[1]) not in required:
            raise ImageTaskError(f"Invalid ImageTask inventory row: {key}")
        seen.add(key)


def executable_coverage(
    tasks: list[dict[str, Any]], expected_children: list[str], required: dict[str, int],
) -> dict[str, Any]:
    children: dict[str, dict[str, Any]] = {}
    for child in map(str, expected_children):
        ready_counts = {
            family: sum(
                1 for task in tasks
                if task.get("child") == child
                and role_prefix(task.get("role")) == family
                and task.get("formation_status") == "ready"
            )
            for family in required
        }
        missing = [family for family, count in required.items() if ready_counts[family] < int(count)]
        children[child] = {
            "status": "ready" if not missing else "partial",
            "ready_counts": ready_counts,
            "missing_required_roles": missing,
        }
    return {
        "status": "ready" if children and all(row["status"] == "ready" for row in children.values()) else "partial",
        "children": children,
    }


def validate_image_task(row: Any, *, job=None) -> None:
    if not isinstance(row, dict) or row.get("schema_version") != IMAGE_TASK_SCHEMA_VERSION:
        raise ImageTaskError("Invalid ImageTask")
    expected = _TASK_READY_FIELDS if row.get("formation_status") == "ready" else _TASK_BLOCKED_FIELDS
    if set(row) != expected:
        raise ImageTaskError(f"ImageTask has unknown or missing fields: {sorted(set(row) ^ expected)}")
    required = (
        "policy_version", "category_id", "child", "role", "role_family",
        "formation_status", "logical_task_id", "input_revision_id", "task_fingerprint",
        "output_dir", "prompt_contract_version",
    )
    missing = [key for key in required if row.get(key) in (None, "", [], {})]
    if missing or row.get("policy_version") != IMAGE_TASK_POLICY_VERSION:
        mismatch = ""
        if row.get("policy_version") != IMAGE_TASK_POLICY_VERSION:
            mismatch = (
                f" policy_version found={row.get('policy_version')!r} "
                f"expected={IMAGE_TASK_POLICY_VERSION!r}; task_fingerprint={row.get('task_fingerprint')!r}"
            )
        raise ImageTaskError(
            f"ImageTask is incomplete: missing={missing};{mismatch} "
            "regenerate the current ImageTask artifact from the active brief contract"
        )
    if row["formation_status"] not in {"ready", "blocked"}:
        raise ImageTaskError("ImageTask formation status is invalid")
    if row['formation_status'] == 'blocked' and (
            row['formation_failure_owner'] not in {'brief', 'observation', 'tool'}
            or not row['formation_reason'] or not row['formation_reason_code']):
        raise ImageTaskError('Blocked ImageTask has no valid failure responsibility')
    if row["formation_status"] == "ready":
        needed = (
            "family_design_id", "family_art_direction", "source_path", "source_sha256",
            "source_intent_revision_id", "generation_references",
            "measurement_authority",
            "execution_profile",
        )
        if row.get("role_family") in {"main", "scene"}:
            needed += ("image_direction",)
        absent = [key for key in needed if row.get(key) in (None, "", [], {})]
        if absent:
            raise ImageTaskError(f"Ready ImageTask is incomplete: {absent}")
        references = row["generation_references"]
        try:
            validate_reference_set(references, child=row["child"], edit_base_sha256=row["edit_base_sha256"])
        except ValueError as exc:
            raise ImageTaskError(str(exc)) from exc

    if row.get('task_fingerprint') != _task_fingerprint(row):
        # A settled or in-flight request is bound to the original compiled text.
        if job and row['formation_status']=='ready' and _recorded_task_prompt(job,row,issued=True):
            return
        raise ImageTaskError("ImageTask content changed")


def revision_edit_task(job, plugin, task):
    from .candidate_state import CandidateStateError
    if task['role_family'] not in {'func','size'}:
        return task
    child,role=task['child'],task['role']
    projected=task
    if _recorded_task_prompt(job,task,issued=True):
        projected, = _expected_rows(job,plugin,selected_children={child},task_keys={(child,role)},
                                    include_optional=True,prior_rows={})
    if projected.get('formation_status')!='ready':
        raise CandidateStateError(projected.get('formation_reason') or 'Current revision contract is unavailable')
    if projected['source_sha256']!=task['source_sha256']:
        raise CandidateStateError('The revision contract selects a different original photograph')

    return projected


def _expected_rows(job: Path, plugin: ProductPlugin, *, include_optional: bool = False, selected_children: set[str] | None = None,
                   task_keys=None, source_keys=None, prior_rows=None, issued_comparisons=None) -> list[dict[str, Any]]:
    family = read_product_family(job, fact_children=selected_children)
    product_type = plugin.category_id
    children = {str(row["asin"]): row for row in family["family"]["children"]}
    scope=read_run_scope(job, family=family)
    include_optional=include_optional or bool(scope.get('image_roles'))
    selected = [asin for asin in scope['selected_children'] if asin in children
                and (selected_children is None or asin in selected_children)]
    sources_by_child: dict[str, list[dict[str, Any]]] = {}
    for row in selected_task_source_intents(job, plugin=plugin, children=selected_children,source_keys=source_keys,include_excluded=True):
        sources_by_child.setdefault(str(row["child"]), []).append(row)
    all_kits = read_visual_design_kits(job, plugin=plugin,children=selected).get("children") or {}
    image_policy = compiled_image_policy(plugin)
    kits = {asin:row for asin,row in all_kits.items() if asin in children}
    if prior_rows is None:
        task_file = job / 'reports' / IMAGE_TASK_ARTIFACT
        prior_rows = {(t['child'],t['role']):t for t in read_image_tasks(job,children=selected_children,task_keys=task_keys)['tasks']} if task_file.is_file() else {}
    rows: list[dict[str, Any]] = []
    for asin in selected:
        design_kit = kits.get(asin)
        if not isinstance(design_kit, dict):
            # The brief/design-kit task is the single authority for this
            # failure.  Do not fan one upstream failure out into a blocked
            # ImageTask for every expected role.
            continue
        inventory=design_kit['output_inventory']
        local_sources=sources_by_child.get(asin, [])
        if local_sources:
            try:
                current_style=style_input(_source_manifest(local_sources),inventory,brand_design_brief(job),
                                          child=children[asin],product_type=product_type)
            except VisualDesignKitError:
                continue  # Child-level failure is reported once by brief.
            if current_style!=design_kit['style_input']:
                continue  # A failed redesign cannot lend its stale style to this child.
            # A revoked declaration is no longer evidence, including on a scoped resume.
            if any(c.get('measurement_statements') for c in design_kit['product_claims']):
                claims=compact_product_claims(children[asin],job=job,category_id=product_type,
                                              sources=_source_manifest(local_sources,job=job))
                design_kit={**design_kit,'product_claims':claims}
        specs = task_specs(
            children[asin], sources_by_child.get(asin, []), inventory=inventory, subject_id=design_kit['style_input']['source_id'],
            include_optional=include_optional,
            required_counts=required_role_policy(plugin).counts if not include_optional else None,
        )
        if task_keys is not None:
            specs = [spec for spec in specs if (asin, spec['role']) in task_keys]
        if not specs:
            continue

        for spec in specs:
            inputs=dict(job=job,plugin=plugin,child=children[asin],spec=spec,design_kit=design_kit,
                        image_policy=image_policy,product_type=product_type)
            task=_form_task(**inputs,prior_rows=prior_rows)
            rows.append(task)
            if issued_comparisons is not None and task is prior_rows.get((asin,spec['role'])):
                issued_comparisons.append(_compare_issued(task,inputs))
    return sorted(rows, key=lambda row: (row["child"], _role_sort_key(row["role"])))


def _compare_issued(issued,inputs):
    """Compare the retained receipt with today's authorized inputs without replacing either."""
    import hashlib
    from .image_provider_transport import _panel_bytes
    from .paths import resolve_job_owned_path
    job=inputs['job']
    result={'child':issued['child'],'role':issued['role'],'adopted':False,'status':'unavailable'}
    def describe(task,prompt):
        refs=[]
        for ref in task['generation_references']:
            view={k:ref[k] for k in ('source_id','sha256','measurement_panel','detail_panel') if k in ref}
            box=ref.get('measurement_panel') or ref.get('detail_panel')
            if box:
                raw=resolve_job_owned_path(job,ref['path']).read_bytes()
                if hashlib.sha256(raw).hexdigest()!=ref['sha256']:raise ImageTaskError('Crop source bytes changed')
                view['panel_sha256']=hashlib.sha256(_panel_bytes(raw,box)).hexdigest()
            refs.append(view)
        return {'source_sha256':task['source_sha256'],'edit_base_sha256':task['edit_base_sha256'],

                'references':refs,'purpose':task['image_direction'],
                'measurements':input_revision_id(task['measurement_authority']),
                'direction':input_revision_id([task['family_art_direction'],task['image_direction']]),
                'prompt_sha256':hashlib.sha256(prompt.encode()).hexdigest()}
    try:
        original=_recorded_task_prompt(job,issued,issued=True)
        if not original:return {**result,'reason':'Issued prompt unavailable'}
        proposed=_form_task(**inputs,prior_rows={})
        if proposed['formation_status']!='ready':return {**result,'reason':proposed['formation_reason']}
        before=describe(issued,original)
        after=describe(proposed,compile_task_prompt(task=proposed))
    except (OSError,ValueError,KeyError,TypeError,ImageTaskError) as exc:
        return {**result,'reason':type(exc).__name__}
    changes={k:{'issued':v,'proposed':after[k]} for k,v in before.items() if v!=after[k]}
    return {**result,'status':'issued_retained' if changes else 'identical','changes':changes}


def _form_task(
    *, job: Path, plugin: ProductPlugin, child: dict[str, Any], spec: dict[str, Any],
    design_kit: dict[str, Any], image_policy: dict[str, Any],
    product_type: str, prior_rows=None,
) -> dict[str, Any]:
    role = str(spec["role"])
    family = role_prefix(role)
    image_policy={'main_image_policy':image_policy['main_image_policy']} if family=='main' else {}
    source = spec.get("source")
    source_path = str((source or {}).get("source_path") or "")
    source_sha256 = str((source or {}).get("source_sha256") or "")
    base = {
        "schema_version": IMAGE_TASK_SCHEMA_VERSION,
        "policy_version": IMAGE_TASK_POLICY_VERSION,
        "category_id": plugin.category_id,
        "child": str(child["asin"]),
        "role": role,
        "role_family": family,
        "logical_task_id": logical_task_id("generate", child=str(child["asin"]), role=role),
        "output_dir": f"images/generated/{child['asin']}/{role}",
        "prompt_contract_version": PROMPT_CONTRACT_VERSION,
        "category_image_policy": image_policy,
        "source_path": source_path,
        "source_sha256": source_sha256,
    }
    if prior_rows is None:
        prior_rows = {(t['child'], t['role']): t for t in read_image_tasks(
            job, task_keys={(base['child'], role)}, missing_ok=True)['tasks']}
    prior = prior_rows.get((base['child'], role))
    if prior and family=='main' and prior['category_image_policy'].get('main_image_policy') != image_policy['main_image_policy']:
        prior = None

    if source is None:
        return _blocked(base,spec.get('reason') or 'Missing source',reason_code='source_evidence_missing',failure_owner='observation')
    try:
        sid=f"source_{int(source['source_index']):02d}"
        if source.get('child')!=child['asin'] or design_kit['child']!=child['asin'] or source['role']=='excluded_wrong_variant':
            raise ImageTaskError('Source does not belong to the current variant')
        source=dict(source,source_id=sid,observation=source['visual_evidence'])
        if not has_visible_product_evidence(source['observation']):
            return _blocked(base,'Current product evidence is unresolved',reason_code='source_evidence_missing',failure_owner='observation')
        reference=source_reference(source,job=job,child=child['asin'],kind='edit_base')
        image_direction=local_purpose(source,family)
        metadata=read_json(job/'job.json') if (job/'job.json').is_file() else {}
        references=[reference]
        repeated_captions=set()
        if family=='func' and image_direction.get('setup'):
            count=fact_resolutions(child).get('sold_unit_count',{}).get('value')
            references,repeated_captions=guide_references(reference,source,spec.get('subject_source'),job=job,count=count)
            if len(references)>1:
                image_direction['split_subject']=True
        facts=task_facts(child,product_type=product_type,family=family,purpose=image_direction,metadata=metadata)
        if repeated_captions:
            image_direction['cues']=[cue for cue in image_direction['cues'] if cue not in repeated_captions]
        art_direction=design_kit['family_art_direction']
        measurement=measurement_authority(role,source,design_kit['product_claims'])
        if family=='size' and measurement['mode']=='source_image' and not facts.get('measurement scope'):
            image_direction.update(diagram_context(child,source,measurement))
        if (prior and prior['formation_status']=='ready' and prior['source_sha256']==source_sha256
                and prior['product_facts']==facts and prior['family_art_direction']==art_direction
                and prior['measurement_authority']==measurement
                and _recorded_task_prompt(job,prior,issued=True)):
            return prior
        fields = {
            **base,
            "family_design_id": str(design_kit.get("family_design_id") or design_kit.get("input_revision_id") or ""),
            "family_art_direction": art_direction,
            "source_intent_revision_id": str(source.get("input_revision_id") or ""),
            "source_index": int(source.get("source_index") or 0),
            "source_path": source["source_path"],
            "source_sha256": source["source_sha256"],
            "generation_references": references,
            "edit_base_sha256": references[0]["sha256"],
            "reference_mode": f"{family}_source_edit",
            "product_facts": facts,
            "measurement_authority": measurement,

            "image_direction": image_direction,
            "execution_profile": execution_profile(family, measurement),
            "formation_status": "ready",
            "formation_reason": "",
        }
        fields["task_fingerprint"] = _task_fingerprint(fields)

        fields["input_revision_id"] = fields["task_fingerprint"]
    except Exception as exc:
        return _blocked(base, f"{type(exc).__name__}: {exc}")
    return fields


def _blocked(base: dict[str, Any], reason: str, *, reason_code: str = "", failure_owner: str = 'brief') -> dict[str, Any]:
    row = {
        **base, "formation_status": "blocked", "formation_reason": reason,
        "formation_reason_code": reason_code or "deterministic_block",
        "formation_failure_owner": failure_owner,
    }
    row["task_fingerprint"] = _task_fingerprint(row)
    row["input_revision_id"] = row["task_fingerprint"]
    return row


def _recorded_task_prompt(job, row, *, issued=False):
    """Authenticate the original request bytes without re-executing its removed compiler."""
    from .paths import resolve_job_owned_path
    from .image_response import RESPONSE_SCHEMA, image_receipt_status, response_directory
    relative = Path('reports/image_prompts') / row['child'] / row['role'] / (row['task_fingerprint'] + '.prompt.txt')
    path = resolve_job_owned_path(job, relative)
    if not path.is_file():return None
    prompt = path.read_text(encoding='utf-8')
    if _task_fingerprint(row, compiled_prompt=prompt) != row['task_fingerprint']:return None
    if issued:
        statuses={'finalized'} if issued=='finalized' else {'submitted','received','finalized','resend_authorized'}
        directory = response_directory({**row,'job_dir':str(job),'candidate_revision':0,'prompt':prompt})
        for receipt in directory.glob('*.json'):
            record = read_json(receipt)
            if (record.get('schema') == RESPONSE_SCHEMA and record.get('binding') == directory.name
                    and record.get('submitted_at') and image_receipt_status(record) in statuses):
                return prompt
        # An explicit redraw can be the first paid output under a changed contract.
        from .candidate_state import _manifest_path
        from .image_response import finalized_native_response
        for manifest in _manifest_path(job,row,0).parent.glob('candidate*.json'):
            candidate=read_json(manifest)
            if (candidate.get('revision_mode') in {'full_redraw','targeted_edit'} and candidate.get('candidate_revision',0)>0
                    and candidate.get('task_fingerprint')==row['task_fingerprint'] and candidate.get('task_prompt_fingerprint')==file_sha256(path)):
                finalized_native_response(job,candidate)
                return prompt
        return None
    return prompt


def _task_fingerprint(row: dict[str, Any], *, compiled_prompt=None) -> str:
    """Bind the actual compiled brief, reference pixels and factual execution inputs."""
    projection = {key: row.get(key) for key in ('category_id', 'child', 'role', 'role_family',
        'formation_status', 'policy_version', 'prompt_contract_version', 'execution_profile')}
    if row.get('formation_status') == 'ready':
        projection['compiled_brief'] = compile_task_prompt(task=row) if compiled_prompt is None else compiled_prompt
        projection['product_facts'] = row['product_facts']
        projection['image_policy'] = row['category_image_policy']

        projection['generation_references'] = [reference_semantics(ref, execution=True) for ref in row['generation_references']]
        projection['measurements'] = [{key: value for key, value in measurement.items() if key != 'confidence'}
                                      for measurement in row['measurement_authority'].get('measurement_groups', [])]
    else:
        projection.update({key: row.get(key) for key in ('formation_reason', 'formation_reason_code', 'formation_failure_owner', 'source_sha256')})
    return input_revision_id(projection)


def _task_failure(row: dict[str, Any], job: Path) -> dict[str, Any]:
    return {
        "task": {
            "logical_task_id": logical_task_id("brief", child=row["child"], role=row["role"]),
            "input_revision_id": row["input_revision_id"], "child": row["child"], "role": row["role"],

        },
        "failure_owner": "classify" if row.get('formation_reason_code') == 'source_evidence_missing' else row['formation_failure_owner'],
        "task_status": 'blocked',
        "error": row.get("formation_reason") or "image task blocked",
    }


def _role_sort_key(role: str) -> tuple[int, str]:
    return ({"main": 0, "scene": 1, "func": 2, "size": 3}.get(role_prefix(role), 9), role)
