from __future__ import annotations

from .measurement_sources import statement_evidence

from pathlib import Path
from typing import Any

from .asset_manager import read_download_manifest
from .candidate_state import CandidateStateError, current_candidate, candidate_prompt_current, production_candidate_error
from .design_reference_library import production_reference_error
from .final_source_intents import read_final_source_intents
from .image_prompt_compiler import image_branch_currentness, read_image_prompts
from .image_task_inputs import release_candidate_fingerprint
from .image_tasks import read_image_tasks, role_prefix, validate_task_inventory
from .io import read_json, utc_now, write_json
from .plugin import ProductPlugin
from .product_family import ProductFamilyError, read_product_family
from .required_role_policy import required_role_policy
from .run_scope import row_in_scope, scoped_family_children
from .status import load_status


RELEASE_SCHEMA_VERSION = "release-manifest-v8"
RELEASE_ARTIFACT = "release_manifest_v7.json"
GALLERY_ATTACHMENT_KINDS = {"edit_base", "product_evidence", "measurement_evidence"}


class ReleaseManifestError(RuntimeError):
    pass


def build_release_manifest(*, job_dir: str | Path, plugin: ProductPlugin, limit: int = 0,
                           work_children: tuple[str, ...] = (),
                           read_only: bool = False) -> dict[str, Any]:
    del limit
    job_path = Path(job_dir).resolve()
    family = _product_family(job_path)
    family_children = scoped_family_children(family, job_path)
    expected_children = [str(row['asin']) for row in family_children]
    if (family.get('source') or {}).get('child_fetch_errors'):
        from .run_scope import scoped_children
        expected_children = scoped_children(job_path)
    goal_children=list(expected_children)
    active=None
    if work_children:
        from .run_scope import execution_children
        active=execution_children(job_path,work_children)
        expected_children=[child for child in expected_children if child in active]
    inventory = read_image_tasks(job_path, category_id=plugin.category_id, children=active, missing_ok=True)
    unit_tasks = inventory['tasks']
    issues = list(inventory.get('issues', []))
    policy = required_role_policy(plugin)
    branch_current, branch_reason = image_branch_currentness(job_path, plugin,**({'task_keys':{(t['child'],t['role']) for t in unit_tasks}} if active is not None else {}))
    branch_issues={}
    if not branch_current:
        available=unit_tasks
        for task in available:
            key=(task['child'],task['role'])
            current,reason=image_branch_currentness(job_path,plugin,task_keys={key})
            if not current:branch_issues[key]=reason
        branch_current=any((t['child'],t['role']) not in branch_issues for t in available)
    if not branch_current:
        tasks = unit_tasks
        source_coverage = source_inventory_coverage(job_path=job_path, plugin=plugin, tasks=tasks, children=active, delivered_bindings={})
        required_counts=_order_required_counts(policy.counts,source_coverage)
        production_completion = _production_task_completion(
            [], expected_required=len(expected_children)*sum(required_counts.values()),
            source_coverage=source_coverage, image_branch_error=branch_reason,
        )
        children = {
            child: {
                "status": "incomplete",
                "approved_counts": {},
                "missing_required_roles": list(required_counts),
                "unresolved_tasks": [],
                "optional_unresolved_tasks": [],
            }
            for child in expected_children
        }
        payload = _with_release_diagnostics({
            "schema_version": RELEASE_SCHEMA_VERSION,
            "job_id": job_path.name,
            "category_id": plugin.category_id,
            "required_role_counts": required_counts,
            "required_role_policy_id": policy.policy_id,
            "status": "failed",
            "image_listing_readiness": "failed",
            "production_task_completion": production_completion,
            "source_inventory_coverage": source_coverage,
            "image_inventory_issues": issues,
            "children": children,
            "rows": [],
        }, job_path)
        if work_children:payload.update(execution_view=True,goal_children=goal_children)
        return payload if read_only or work_children else _persist_release_manifest(job_path, payload)
    tasks = unit_tasks
    keys={(t['child'],t['role']) for t in tasks}
    prompt_inventory=read_image_prompts(job_path,category_id=plugin.category_id,task_keys=keys)
    prompts=prompt_inventory['prompts']
    issues.extend(prompt_inventory.get('issues', []))
    prompt_by_key={(r['child'],r['role']):r for r in prompts}
    validate_task_inventory(tasks, expected_children, policy.counts)
    rows: list[dict[str, Any]] = []
    delivered_bindings = {}
    parent = str(family["family"]["parent_asin"])
    states = load_status(job_path).get("tasks", {})
    for task in tasks:
        key = (task["child"], task["role"])
        formation_error = branch_issues.get(key, '')
        candidate_error = ''
        try:
            candidate = (current_candidate(job_path, task, read_only=read_only, current_prompt=prompt_by_key.get(key))
                         if task['formation_status'] == 'ready' and not formation_error else {})
        except CandidateStateError as exc:
            candidate = {}
            candidate_error = f"CandidateStateError: {exc}"
        prompt_current = candidate_prompt_current(
            task=task,
            candidate=candidate,
            prompt=prompt_by_key.get(key),
        ) if candidate else False
        stale_candidate_prompt = bool(candidate and not prompt_current)
        if stale_candidate_prompt:
            candidate_error = 'Candidate has no verified binding to the current task prompt'
            candidate = {}
        reference_error = (production_candidate_error(candidate) if candidate else '') or production_reference_error(job_path, task)
        generation_state = states.get(task['logical_task_id'], {})
        if generation_state.get('input_revision_id') != task['input_revision_id']:
            generation_state = {}
        receipt_evidence = {}
        if task["formation_status"] == "blocked" or formation_error:
            final = "blocked_task"
        elif candidate_error:
            final = "blocked_candidate"
        elif not candidate:
            from .image_response import receipt_work
            from .image_provider_common import CandidateCommitError
            try:
                final,receipt_evidence=receipt_work(job_path,task,prompt_by_key[key]['prompt'],generation_state)
            except (CandidateCommitError, ValueError, OSError) as exc:
                final,candidate_error='awaiting_receipt',str(exc)
        elif reference_error:
            final = "blocked_reference"
        else:
            final = "approved"
            delivered_bindings[key] = (candidate.get('response_binding', ''), candidate.get('response_attempt_id', ''))
        references=[{k:r.get(k) for k in ('source_id','path','sha256','purpose','kind')}
                    for r in task.get('generation_references',[]) if r.get('kind')!='design_reference']
        if candidate.get('revision_mode')=='targeted_edit':
            from .candidate_state import _manifest_path
            original=read_json(_manifest_path(job_path,task,candidate['candidate_revision']))
            parent_ref=original['generation_references'][0]
            references.append({**parent_ref,'source_id':'edit_parent','purpose':'Earlier candidate, not independent product truth'})
        rows.append({
            "parent": parent,
            "child": task["child"],
            "role": task["role"],
            "role_prefix": role_prefix(task["role"]),
            "template_priority": (task.get("image_direction") or {}).get("template_priority","normal"),
            "required_slot": False,
            "local_path": str(candidate.get("candidate_path") or ""),
            "candidate_sha256": str(candidate.get("candidate_sha256") or ""),
            "release_candidate_fingerprint": release_candidate_fingerprint(task, candidate) if candidate else "",
            "source_sha256": task["source_sha256"],
            'statement_evidence':statement_evidence(task),
            "final_decision": final,
            "receipt_evidence": receipt_evidence,
            "formation_status": task["formation_status"],
            "task_state": str(generation_state.get("status") or ""),
            'recovery': {key:generation_state[key] for key in ('reason_code','next_action','resume_condition','remote_request_allowed') if key in generation_state},
            'request_outcome': generation_state.get('request_outcome', ''),
            "task_error": (
                task.get("formation_reason")
                or formation_error
                or candidate_error
                or reference_error
                or ("candidate prompt is stale" if stale_candidate_prompt else "")
                or generation_state.get("error")
                or ""
            ),
            'reference_images':references,
        })
    source_coverage = source_inventory_coverage(job_path=job_path, plugin=plugin, tasks=tasks, children=active,
                                               delivered_bindings=delivered_bindings)
    by_slot = {}
    for source in source_coverage['rows']:
        for attachment in source.get('sent_attachments', []):
            by_slot.setdefault((source['child'],attachment['role']), []).append(attachment)
    for row in rows:
        row['sent_source_attachments'] = sorted(by_slot.get((row['child'],row['role']), []),
                                                key=lambda a:(a['receipt'],a['attachment_number']))
    named = source_coverage.get('requested_roles', [])
    required_counts=_order_required_counts(policy.counts,source_coverage)
    _assign_required_slots(rows, required_counts, selected_roles=named if source_coverage.get('scope_mode')!='production' else ())
    children = _child_status(rows, required_counts, expected_children)
    from .run_scope import requested_image_slots
    named_scope=requested_image_slots({'image_roles':named,'mode':source_coverage.get('scope_mode')},policy.counts)
    frozen={child:named_scope or [r['role'] for r in rows if r['child']==child]
            for child in expected_children} if active is None else {}
    production_completion = _production_task_completion(
        rows, expected_required=len(expected_children)*sum(required_counts.values()), source_coverage=source_coverage,
        frozen=frozen)
    if issues:
        production_completion.update(frozen_inventory_complete=False, full_image_delivery_complete=False)
    image_listing_readiness = _release_status(children)
    payload: dict[str, Any] = {
        "schema_version": RELEASE_SCHEMA_VERSION,
        "job_id": job_path.name,
        "category_id": plugin.category_id,
        "required_role_counts": required_counts,
        "required_role_policy_id": policy.policy_id,
        "status": image_listing_readiness,
        "image_listing_readiness": image_listing_readiness,
        "production_task_completion": production_completion,
        "source_inventory_coverage": source_coverage,
        "image_inventory_issues": issues,
        "children": children,
        "rows": rows,
    }
    if work_children:payload.update(execution_view=True,goal_children=goal_children)
    payload = _with_release_diagnostics(payload, job_path)
    return payload if read_only or work_children else _persist_release_manifest(job_path, payload)


def approved_release_rows(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {**{str(key): str(value or "") for key, value in row.items()}, "required_slot": row.get("required_slot") is True}
        for row in manifest.get("rows") or []
        if row.get("final_decision") == "approved"
    ]


def release_submit_ready(manifest: dict[str, Any]) -> bool:
    return all((
        manifest.get('execution_view') is not True,
        manifest.get("status") == "success",
        (manifest.get("production_task_completion") or {}).get("status") == "success",
    ))


def image_actionable(s):
    return s.get('final_decision') in {'switch_provider','recover_local'} or (
        s.get('final_decision')=='awaiting_generation' and (bool(s.get('receipt_evidence')) or
        (s.get('request_outcome')!='unknown' and (s.get('recovery') or {}).get('remote_request_allowed') is not False)))


def image_progress(release,job=None):
    slots=release.get('rows',[])
    completion=release.get('production_task_completion') or {}
    required=completion.get('required',{})
    approved=sum(s.get('final_decision')=='approved' for s in slots)
    optional=[s for s in slots if not s.get('required_slot')]
    coverage = release.get('source_inventory_coverage') or {}
    unformed=completion.get('unformed_planned_slots',coverage.get('unformed_slots',[]))
    inventory=coverage.get('rows',[])
    covered=coverage.get('covered_count')
    basis='sent_attachments'
    unresolved=coverage.get('unresolved_count')
    if (inventory or coverage.get('source_count')) and not (inventory and all('sent_attachments' in row for row in inventory)):
        from .delivery_package import archived_source_count
        covered=archived_source_count(job,release) if job and inventory else None
        basis='archived_receipts' if covered is not None else 'unverified'
        unresolved=None if covered is None else max(0,sum(r.get('status') not in {'reference_only','excluded_wrong_variant','outside_slot_selection'} for r in inventory)-covered)
    pending=0
    whole=[]
    if job:
        from .planning_journal import PlanningJournal, journal_path
        for child in sorted({r['child'] for r in [*slots,*unformed,*inventory] if r.get('child')}):
            path=journal_path(Path(job),child)
            if not path.is_file():continue
            try:book=read_json(path)
            except (OSError,ValueError):continue  # The read-only planning detail reports damaged journals.
            ids=PlanningJournal.pending_request_ids(book)
            pending+=len(ids)
            if any(book['requests'][key]['kind']=='plan' for key in ids):whole.append(child)
    return {**({'planning_pending':pending,'waiting_children':whole} if pending else {}),
        'requested_roles':coverage.get('requested_roles') or [],
        'source_responded':coverage.get('responded_source_count'),
        'full_image_delivery_complete':completion.get('full_image_delivery_complete'),
        'source_count':coverage.get('source_count'),'source_covered':covered,'source_coverage_basis':basis,
        'source_submitted':coverage.get('submitted_source_count'),'source_started':coverage.get('submission_started_source_count'),
        'historical_coverage':coverage.get('covered_count') if basis!='sent_attachments' else None,
        'source_unresolved':unresolved, 'unformed':len(unformed),
        'reference_only':sum(r.get('status')=='reference_only' for r in coverage.get('rows',[])),
        'planned_total':len({(r.get('child'),r.get('role')) for r in [*slots,*unformed]}),
        'total':len(slots),'done':approved,'optional_total':len(optional),
        'optional_done':sum(s.get('final_decision')=='approved' for s in optional),
        'receipt_waiting':sum(s.get('final_decision')=='awaiting_receipt' or (s.get('request_outcome')=='unknown' and not image_actionable(s) and s.get('final_decision')!='approved') for s in slots),
        'required_done':required.get('approved_count',0),'required_total':required.get('expected_count'),
        'optional_waiting':sum(not s.get('required_slot') and s.get('final_decision')!='approved' and not image_actionable(s) for s in slots),
        'actionable':sum(image_actionable(s) for s in slots)}


def required_task_keys(manifest: dict[str, Any], children=()) -> set[tuple[str,str]]:
    """Use the same best-usable role slots for scheduling and release."""
    selected=set(children)
    return {(row['child'],row['role']) for row in manifest.get('rows',[])
            if row.get('required_slot') is True and (not selected or row['child'] in selected)}


def release_order_complete(manifest: dict[str, Any]) -> bool:
    """Qualified inventory. A finished test run can still have uncovered originals."""
    return release_submit_ready(manifest) and manifest['production_task_completion'].get('full_image_delivery_complete') is True


def receipt_source_attachments(record,key,path, *, include_pending=False):
    from .image_response import RESPONSE_SCHEMA
    import re
    path=Path(path)
    audit=record.get('request_audit') or {}
    delivered_receipt = record.get('status') == 'finalized' and bool(record.get('raw_sha256'))
    if not (delivered_receipt or include_pending and record.get('submitted_at') and record.get('status') != 'prepared'):
        return
    if (record.get('schema')!=RESPONSE_SCHEMA or record.get('binding')!=path.parent.name or audit.get('response_binding')!=path.parent.name
            or audit.get('attempt_id')!=path.stem or audit.get('logical_task_id')!=f'generate:{key[0]}:{key[1]}'):
        return
    refs, inputs = audit.get('references', []), audit.get('inputs', [])
    if len(refs)!=len(inputs):return
    for index,(ref,sent) in enumerate(zip(refs,inputs),1):
        if (ref.get('kind') not in GALLERY_ATTACHMENT_KINDS
                or not re.fullmatch(r'source_\d+',str(ref.get('source_id')))
                or not re.fullmatch('[0-9a-f]{64}',str(ref.get('sha256')))
                or ref.get('attachment_number')!=index or ref.get('sha256')!=sent.get('original_sha256')
                or not re.fullmatch('[0-9a-f]{64}',str(sent.get('sent_sha256')))
                or any(ref.get(k) != sent.get(k) for k in ('measurement_panel','detail_panel'))):
            continue
        use = {'role':key[1],'kind':ref['kind'],'sent_sha256':sent['sent_sha256'],
               'receipt':path.as_posix(),'attachment_number':index,'source_id':ref['source_id'],
               'original_sha256':ref['sha256']}
        use.update({k:sent[k] for k in ('measurement_panel','detail_panel') if k in sent})
        yield use


def image_attempt_phase(record,path,*,delivered=False):
    """A local attempt identifier by itself proves no remote transmission."""
    from .image_response import confirmed_provider_failure, image_receipt_status
    if delivered:return 'delivered'
    if record.get('raw_sha256') or record.get('body_sha256'):return 'response_received'
    if not record.get('status') or record['status']=='prepared':return 'prepared'
    if record.get('known_not_executed') or confirmed_provider_failure(Path(path),record) or image_receipt_status(record)=='known_failure':
        return 'provider_failed'
    audit=record.get('request_audit') or {}
    if audit.get('http_status') or audit.get('edge_trace_id') or audit.get('transport_phase')=='response_headers_received':
        return 'gateway_result_unknown'
    return 'local_submission_started'


def _sent_source_attachments(job, tasks, delivered_bindings, errors):
    """Read preparation, remote acknowledgement and delivery from the same ordered receipt evidence."""
    import re
    indexed = {}
    active = {t.get('logical_task_id',f"generate:{t['child']}:{t['role']}"):t for t in tasks}
    if not active:return indexed
    if delivered_bindings is None:
        delivered_bindings = {}
        for task in active.values():
            if task.get('formation_status') != 'ready':
                continue
            try:
                candidate = current_candidate(job,task,read_only=True)
            except CandidateStateError:
                continue
            if candidate and not production_candidate_error(candidate):
                delivered_bindings[task['child'],task['role']] = (candidate['response_binding'],candidate['response_attempt_id'])
    root = job/'reports/image_responses'
    delivered_paths = {root/binding/(attempt+'.json') for binding, attempt in delivered_bindings.values()
                       if re.fullmatch('[0-9a-f]{64}',binding) and re.fullmatch('[0-9a-f]{32}',attempt)}
    # All settled slots are direct lookups. Inspect remaining receipts once per manifest, never once per source.
    pending = {(t['child'],t['role']) for t in active.values()} - delivered_bindings.keys()
    paths = sorted(root.glob('*/*.json')) if pending else sorted(delivered_paths)
    for path in paths:
        try:
            record = read_json(path)
        except (ValueError,OSError) as exc:
            if path in delivered_paths:errors.append(f'{path.relative_to(job)}: {exc}')
            continue
        audit = record.get('request_audit') or {}
        task = active.get(audit.get('logical_task_id'))
        if not task:continue
        key = task['child'],task['role']
        current = delivered_bindings.get(key) == (path.parent.name,path.stem)
        if not current and (key not in pending or not task.get('task_fingerprint')
                            or audit.get('task_fingerprint') != task['task_fingerprint']):
            continue
        phase=image_attempt_phase(record,path,delivered=current)
        for use in receipt_source_attachments(record,key,path.relative_to(job),include_pending=not current):
            indexed.setdefault((key[0],use['source_id'],use['original_sha256']),[]).append(
                {**use,'phase':phase,'attempt_id':path.stem})
    return indexed


def source_inventory_coverage(
    *, job_path: Path, plugin: ProductPlugin, tasks: list[dict[str, Any]], children=None, delivered_bindings=None,
) -> dict[str, Any]:
    """Audit every scoped source; consumption validity stays with bound tasks."""
    authority_errors: list[str] = []
    try:
        from .run_scope import read_run_scope
        scope=read_run_scope(job_path)
        selected={c for c in scope['selected_children'] if children is None or c in children}
        downloads = [
            row for row in read_download_manifest(job_path).get("rows") or []
            if isinstance(row, dict) and row.get('child') in selected and row_in_scope(job_path, row, scope=scope)
        ]
    except Exception as exc:
        return {
            "status": "incomplete",
            "source_count": 0,
            "covered_count": 0,
            "unresolved_count": 0,
            "authority_errors": [f"DownloadManifestV2 unavailable: {type(exc).__name__}: {exc}"],
            "rows": [],
        }
    try:
        intent_rows = read_final_source_intents(job_path, plugin=plugin, require_current=False,children=selected)
    except Exception as exc:
        intent_rows = []
        authority_errors.append(f"FinalSourceIntentV2 unavailable: {type(exc).__name__}: {exc}")
    intents = {
        (str(row.get("child") or ""), int(row.get("source_index") or 0)): row
        for row in intent_rows
    }
    present = {(str(row.get('child') or ''), row.get('index')) for row in downloads}
    for child, indexes in scope['selected_sources'].items():
        if child not in selected:continue
        downloads.extend({'child': child, 'index': idx, 'status': 'missing',
                          'error': 'Frozen source has no download record'} for idx in indexes if (child,idx) not in present)
    named = scope.get('image_roles', [])
    from .visual_design_kit import _read_previous,VISUAL_DESIGN_KIT_ARTIFACT
    planned={};observed=set()
    try:
        if (job_path/'reports'/VISUAL_DESIGN_KIT_ARTIFACT).is_file():
            design_issues=[]
            kits=_read_previous(job_path,plugin.category_id,children=selected,issues=design_issues)
            authority_errors.extend(f"{e['child']}: {e['reason']}" for e in design_issues)
            for c,kit in kits.items():
                if c in selected:
                    planned[c]=kit['output_inventory']
                    observed.update((c,r['source_id'],r['source_sha256'],r['input_revision_id']) for r in kit['source_references'])
    except (OSError,ValueError,RuntimeError) as exc:
        authority_errors.append('Plan inventory unavailable: '+str(exc)[:240])
    task_keys={(r['child'],r['role']) for r in tasks}
    unformed=[{'child':c,**slot} for c,slots in planned.items() for slot in slots if (c,slot['role']) not in task_keys]
    missing_sources={(r['child'],r['source_id']) for r in unformed}
    sent = _sent_source_attachments(job_path,tasks,delivered_bindings,authority_errors)
    allocated = {}
    for task in tasks:
        child, role = task['child'], task['role']
        if task.get('formation_status') == 'ready':
            attachments = [(ref['source_id'], ref['sha256']) for ref in task['generation_references']
                           if ref['kind'] in GALLERY_ATTACHMENT_KINDS]
        elif isinstance(task.get('source_index'), int):
            attachments = [(f"source_{task['source_index']:02d}", task.get('source_sha256'))]
        else:
            continue
        for source_id, source_sha in attachments:
            allocated.setdefault((child, source_id, source_sha), set()).add(role)
    coverage_rows: list[dict[str, Any]] = []
    for download in sorted(
        downloads,
        key=lambda row: (str(row.get("child") or ""), int(row.get("index") or 0)),
    ):
        child = str(download.get("child") or "")
        index = int(download.get("index") or 0)
        base = {
            "child": child,
            "source_index": index,
            "source_id": f"source_{index:02d}",
            "download_status": str(download.get("status") or ""),
            "source_sha256": str(download.get("source_sha256") or ""),
        }
        requests = sent.get((child,base['source_id'],base['source_sha256']), [])
        uses = [use for use in requests if use['phase'] == 'delivered']
        base['sent_attachments'] = uses
        base['request_attachments'] = requests
        base['allocated_roles'] = sorted(allocated.get((child, base['source_id'], base['source_sha256']), ()))
        if download.get("status") != "ok":
            coverage_rows.append({
                **base,
                "final_role": "",
                "source_intent_revision_id": "",
                "image_task_roles": [],
                "status": "download_failed",
                "blocking_reason": str(download.get("error") or "source download failed"),
            })
            continue
        intent = intents.get((child, index))
        if not isinstance(intent, dict):
            coverage_rows.append({
                **base,
                "final_role": "",
                "source_intent_revision_id": "",
                "image_task_roles": [],
                "status": "source_intent_missing",
                "blocking_reason": "downloaded source has no FinalSourceIntentV2 row",
            })
            continue
        role = str(intent.get("role") or "")
        revision = str(intent.get("input_revision_id") or "")
        if str(intent.get("source_sha256") or "") != str(download.get("source_sha256") or ""):
            coverage_rows.append({
                **base,
                "final_role": role,
                "source_intent_revision_id": revision,
                "image_task_roles": [],
                "status": "source_intent_stale",
                "blocking_reason": "source intent SHA does not match the current download",
            })
            continue
        if intent.get("status") != "success":
            coverage_rows.append({
                **base,
                "final_role": role,
                "source_intent_revision_id": revision,
                "image_task_roles": [],
                "status": "source_intent_failed",
                "blocking_reason": str(intent.get("error") or "source purpose classification failed"),
            })
            continue
        matches = sorted({use['role'] for use in uses})
        if ((child,base['source_id'],base['source_sha256'],revision) in observed and not base['allocated_roles'] and not requests
                and role in {'main','scene','func','size','reference_only'} and (child,base['source_id']) not in missing_sources):
            coverage_rows.append({**base,'final_role':role,'source_intent_revision_id':revision,'image_task_roles':[],
                'status':'outside_slot_selection','blocking_reason':'','disposition_reason':'Not used by the selected gallery'})
            continue
        if role == "excluded_wrong_variant" or (role == "reference_only" and not base['allocated_roles'] and not uses):
            coverage_rows.append({**base, "final_role": role, "source_intent_revision_id": revision,
                                  "image_task_roles": [], "status": role, "blocking_reason": "",
                                  "disposition_reason": intent.get("classification_reason")})
            continue
        if role == 'reference_only':
            base['disposition_reason'] = intent.get('classification_reason')
        missing_roles = sorted(set(base['allocated_roles']) - set(matches))
        delivered_allocation = bool(base['allocated_roles']) and not missing_roles
        if role == "review_required" and not delivered_allocation:
            coverage_rows.append({
                **base,
                "final_role": role,
                "source_intent_revision_id": revision,
                "image_task_roles": [],
                "status": "review_required",
                "blocking_reason": str(intent.get("classification_reason") or "source purpose requires review"),
            })
            continue
        if role == "review_required":
            base['disposition_reason'] = intent.get('classification_reason')
        elif role not in {"main", "scene", "func", "size", "reference_only"}:
            coverage_rows.append({
                **base,
                "final_role": role,
                "source_intent_revision_id": revision,
                "image_task_roles": [],
                "status": "source_intent_unresolved",
                "blocking_reason": "source purpose has no production role",
            })
            continue
        if not uses or missing_roles:
            missing_requests = [use for use in requests if not missing_roles or use['role'] in missing_roles]
            phase = next((s for s in ('response_received','gateway_result_unknown','provider_failed','local_submission_started')
                          if any(use['phase']==s for use in missing_requests)),None)
            reasons = {'gateway_result_unknown':'Gateway replied; original result unknown',
                       'local_submission_started':'Local submission started; remote receipt unknown',
                       'response_received':'Response received; local delivery pending',
                       'provider_failed':'Provider reported failure'}
            coverage_rows.append({
                **base,
                "final_role": role,
                "source_intent_revision_id": revision,
                "image_task_roles": matches,
                "unattached_roles": missing_roles,
                "status": phase or ("awaiting_attachment" if base['allocated_roles'] else "outside_slot_selection" if named else "output_missing"),
                "blocking_reason": reasons.get(phase) or ("No delivered request includes this original for " + ", ".join(missing_roles) if missing_roles else
                                    "No successful image request used this original" if not named else ""),
            })
            continue
        coverage_rows.append({
            **base,
            "final_role": role,
            "source_intent_revision_id": revision,
            "image_task_roles": matches,
            "status": "covered",
            "blocking_reason": "",
        })
    accounted_statuses = {"covered", "outside_slot_selection", "excluded_wrong_variant"}
    if named:
        accounted_statuses.add("reference_only")
    issues = [row for row in coverage_rows if row["status"] not in accounted_statuses]
    from .image_task_inputs import initial_output_inventory
    from .run_scope import requested_image_slots
    formed_children={t['child'] for t in tasks}
    for child in sorted(selected):
        if child in planned or child in formed_children:continue
        available=[intents[child,row['source_index']] for row in coverage_rows if row['child']==child
                   and row.get('source_intent_revision_id') and row['final_role'] in {'main','func','scene','size','reference_only','review_required','excluded_wrong_variant'}]
        if any(r['role']!='excluded_wrong_variant' for r in available):
            counts=required_role_policy(plugin).counts
            required=requested_image_slots(scope,counts) or [
                family if index==1 else f'{family}_{index:02d}' for family,count in counts.items() for index in range(1,count+1)]
            unformed.extend({'child':child,**slot} for slot in initial_output_inventory(available,
                requested_counts=counts,requested_roles=required))
    return {
        "status": (
            "success"
            if coverage_rows and not issues and not authority_errors
            else "warnings"
            if coverage_rows and not authority_errors
            else "unavailable"
        ),
        "requested_roles": named,
        "scope_mode": scope.get("mode"),
        "source_count": len(coverage_rows),
        "excluded_count": sum(row["status"] == "excluded_wrong_variant" for row in coverage_rows),
        "covered_count": sum(bool(row['sent_attachments']) for row in coverage_rows),
        "submitted_source_count": sum(any(u['phase']!='local_submission_started' for u in row['request_attachments'])
                                      for row in coverage_rows),
        "responded_source_count": sum(any(u['phase'] in {'response_received','delivered'} for u in row['request_attachments'])
                                      for row in coverage_rows),
        "submission_started_source_count": sum(bool(row['request_attachments']) for row in coverage_rows),
        "unresolved_count": len(issues),
        "authority_errors": authority_errors,
        "unformed_slots": unformed,
        "rows": coverage_rows,
    }


def _child_status(rows: list[dict[str, Any]], required: dict[str, int], children: list[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for child in children:
        child_rows = [row for row in rows if row["child"] == child]
        counts: dict[str, int] = {}
        for row in child_rows:
            if row["final_decision"] == "approved":
                counts[row["role_prefix"]] = counts.get(row["role_prefix"], 0) + 1
        missing = []
        unresolved = [
            {"role": row.get("role"), "final_decision": row.get("final_decision")}
            for row in child_rows
            if row.get("required_slot") is True and row.get("final_decision") != "approved"
        ]
        required_states: list[str] = []
        for role, count in required.items():
            role_rows = [row for row in child_rows if row["role_prefix"] == role and row.get('required_slot')]
            approved = sum(1 for row in role_rows if row["final_decision"] == "approved")
            decisions = {row["final_decision"] for row in role_rows}
            if approved >= count:
                required_states.append("approved")
            elif decisions & {'awaiting_generation','recover_local','switch_provider'}:
                required_states.append("incomplete")
            else:
                required_states.append("blocked")
            if approved < count:
                missing.append(role)
        optional_unresolved = [
            {"role": row.get("role"), "final_decision": row.get("final_decision")}
            for row in child_rows
            if row.get("required_slot") is False and row.get("final_decision") != "approved"
        ]
        if required_states and all(state == "approved" for state in required_states):
            status = "approved"
        elif "blocked" in required_states:
            status = "blocked"
        elif "incomplete" in required_states:
            status = "incomplete"
        else:
            status = "blocked"
        result[child] = {
            "status": status,
            "approved_counts": counts,
            "missing_required_roles": missing,
            "unresolved_tasks": unresolved,
            "optional_unresolved_tasks": optional_unresolved,
        }
    return result


def _order_required_counts(category_counts, coverage):
    if coverage.get('requested_roles') and coverage.get('scope_mode')!='production':
        from collections import Counter
        return dict(Counter(role_prefix(role) for role in coverage['requested_roles']))
    return category_counts


def _assign_required_slots(rows: list[dict[str, Any]], required: dict[str, int], *, selected_roles=()) -> None:
    """Choose required outputs by current usability, never by source index.

    A bad first func source must not make a later approved func optional.  The
    source rows remain in the manifest for audit, while the best current rows
    satisfy the category role count.
    """
    rank = {
        "approved": 0, "awaiting_generation": 1, "recover_local": 1, "switch_provider": 1, "blocked_candidate": 2,
        "blocked_task": 3, "blocked_reference": 4,
    }
    children = sorted({str(row.get("child") or "") for row in rows})
    for child in children:
        for family, count in required.items():
            candidates = [
                row for row in rows
                if str(row.get("child") or "") == child and row.get("role_prefix") == family
                and (not selected_roles or row['role'] in selected_roles)
            ]
            candidates.sort(key=lambda row: (rank.get(str(row.get("final_decision") or ""), 99), str(row.get("role") or "")))
            for row in candidates[: max(0, int(count))]:
                row["required_slot"] = True


def _release_status(children: dict[str, dict[str, Any]]) -> str:
    statuses = {row["status"] for row in children.values()}
    if children and statuses == {"approved"}:
        return "success"
    if "approved" in statuses:
        return "partial_success"
    return "failed"


def _production_task_completion(
    rows: list[dict[str, Any]], *, expected_required: int, source_coverage: dict[str, Any] | None = None,
    image_branch_error: str = "", frozen=None,
) -> dict[str, Any]:
    required_rows = [row for row in rows if row.get("required_slot") is True]
    optional_rows = [row for row in rows if row.get("required_slot") is False]
    required = _task_completion_section(required_rows, require_nonempty=True)
    optional = _task_completion_section(optional_rows, require_nonempty=False)
    required['expected_count'] = expected_required
    required['not_formed_count'] = max(0, expected_required - len(required_rows))
    if required['not_formed_count']:
        required['status'] = 'incomplete'
    named = (source_coverage or {}).get("requested_roles")
    source_issues = [
        {
            "child": row.get("child"),
            "source_id": row.get("source_id"),
            "status": row.get("status"),
        }
        for row in (source_coverage or {}).get("rows") or []
        if isinstance(row, dict)
        and row.get("status") not in {"covered", "outside_slot_selection", "excluded_wrong_variant"}
        and not (named and row.get("status") == "reference_only")
    ]
    frozen = frozen or {}
    expected = {(child, role) for child, roles in frozen.items() for role in roles}
    expected.update((s['child'],s['role']) for s in (source_coverage or {}).get('unformed_slots',[]))
    formed = {(row['child'], row['role']) for row in rows}
    scope_complete = (bool(expected) and expected.issubset(formed) and not required['not_formed_count']
                      and bool(source_coverage) and not source_coverage.get('authority_errors'))
    in_scope_issues = [r for r in source_issues if not named or any(
        s.get('child') == r['child'] and s.get('source_id') == r['source_id'] and set(s.get('allocated_roles') or ()).intersection(named)
        for s in source_coverage['rows'])]
    return {
        'frozen_inventory_complete': scope_complete,
        'full_image_delivery_complete': scope_complete and source_coverage.get('status') in {'success','warnings'} and not in_scope_issues and required['status']=='success' and not image_branch_error and
            all(row.get('final_decision') == 'approved' for row in rows),
        'unformed_planned_slots': [{'child': c, 'role': r} for c, r in sorted(expected - formed)],
        "status": "incomplete" if image_branch_error else required["status"],
        "task_count": len(rows),
        "required": required,
        "optional": optional,
        "source_inventory_status": (source_coverage or {}).get("status") or "unknown",
        "source_inventory_issues": source_issues,
        "image_branch_error": image_branch_error,
    }


def _task_completion_section(rows: list[dict[str, Any]], *, require_nonempty: bool) -> dict[str, Any]:
    active = [
        {"child": row.get("child"), "role": row.get("role"), "decision": row.get("final_decision")}
        for row in rows
        if image_actionable(row)
    ]
    approved = sum(row.get("final_decision") == "approved" for row in rows)
    terminal_other = len(rows) - approved - len(active)
    status = (
        "success"
        if (rows or not require_nonempty) and approved == len(rows)
        else "incomplete"
        if active or (require_nonempty and not rows)
        else "terminal_partial"
    )
    return {
        "status": status,
        "task_count": len(rows),
        "approved_count": approved,
        "candidate_count": sum(bool(row.get('candidate_sha256')) for row in rows),
        "terminal_nonapproved_count": terminal_other,
        "active_tasks": active,
    }


def _with_release_diagnostics(payload: dict[str, Any], job: Path) -> dict[str, Any]:
    from collections import Counter
    from .planning_journal import PlanningJournal, journal_path

    formed = Counter((row['child'], row['role_prefix']) for row in payload['rows'] if row['required_slot'])
    unformed = []
    for child in payload['children']:
        missing = {role: count - formed[child, role] for role,count in payload['required_role_counts'].items()
                   if count > formed[child, role]}
        if not missing:
            continue
        path = journal_path(job, child)
        reason, ids = 'required_image_plan_missing', []
        if path.is_file():
            try:
                state = read_json(path)
                pending = PlanningJournal.pending_request_ids(state,kind='plan')
                closed = PlanningJournal.authorization_issues(state,kind='plan')
                if pending or closed:
                    reason,ids = ('initial_plan_receipt_pending',pending) if pending else ('initial_plan_recovery_closed',closed)
            except (OSError,ValueError,KeyError,TypeError,AttributeError):
                reason = 'initial_plan_journal_unreadable'
        unformed.append({'child':child,'role_counts':missing,'reason_code':reason,'request_ids':ids})
    required_blockers = [
        {
            "child": str(row.get("child") or ""),
            "role": str(row.get("role") or ""),
            "decision": str(row.get("final_decision") or ""),
            "error": str(row.get("task_error") or ""),
        }
        for row in payload.get("rows") or []
        if isinstance(row, dict)
        and row.get("required_slot") is True
        and row.get("final_decision") != "approved"
    ]
    for child, status in (payload.get("children") or {}).items():
        for role in status.get("missing_required_roles") or []:
            marker = {"child": str(child), "role": str(role), "decision": "missing", "error": ""}
            if marker not in required_blockers:
                required_blockers.append(marker)
    pending_optional = [
        {
            "child": str(row.get("child") or ""),
            "role": str(row.get("role") or ""),
            "decision": str(row.get("final_decision") or ""),
        }
        for row in payload.get("rows") or []
        if isinstance(row, dict)
        and row.get("required_slot") is False
        and row.get("final_decision") != "approved"
    ]
    coverage_warnings = [
        {
            "child": str(row.get("child") or ""),
            "source_id": str(row.get("source_id") or ""),
            "status": str(row.get("status") or ""),
            "reason": str(row.get("blocking_reason") or ""),
        }
        for row in (payload.get("source_inventory_coverage") or {}).get("rows") or []
        if isinstance(row, dict)
        and row.get("status") not in {"covered", "outside_slot_selection", "excluded_wrong_variant", "reference_only"}
    ]
    next_actions: list[str] = []
    branch_error = str((payload.get('production_task_completion') or {}).get('image_branch_error') or '')
    if branch_error:
        next_actions.append('repair_current_image_branch_before_generation')
    elif required_blockers:
        next_actions.append("complete_required_generation_and_validate_bindings")
    if not required_blockers and payload.get("status") == "success":
        from .publish import current_published_release_rows
        required=[r for r in approved_release_rows(payload) if r.get('required_slot')]
        published=current_published_release_rows(job,required,finalized_only=True)
        if len(published)!=len(required):
            next_actions.append("publish_required_candidates")
        elif published:
            from .publish import url_record_current
            from .job import load_job
            policy=load_job(job).get('publication_policy')
            if any(not url_record_current(job,r,policy) for r in published):
                next_actions.append("verify_existing_required_urls")
    if pending_optional:
        next_actions.append("optional_assets_may_be_completed_without_blocking_template")
    if coverage_warnings:
        next_actions.append("inspect_source_coverage_warnings")
    payload["diagnostics"] = {
        "image_branch_error": branch_error,
        "current_candidate_count": sum(bool(row.get('candidate_sha256')) for row in payload.get('rows') or []),
        "image_listing_readiness": payload.get('image_listing_readiness', payload.get('status', 'unknown')),
        "blocking_required": required_blockers,
        'unformed_required': unformed,
        "pending_optional": pending_optional,
        "coverage_warnings": coverage_warnings,
        "next_actions": next_actions,
    }
    return payload


def _product_family(job_path: Path) -> dict[str, Any]:
    try:
        return read_product_family(job_path, source_snapshot=True)
    except (OSError, ProductFamilyError) as exc:
        raise ReleaseManifestError(f"Invalid ProductFamilyV3: {exc}") from exc


def _read_optional_object(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = read_json(path)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _persist_release_manifest(job_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    path = job_path / "reports" / RELEASE_ARTIFACT
    existing = _read_optional_object(path)
    if {key: value for key, value in existing.items() if key != "updated_at"} == payload:
        payload["updated_at"] = str(existing.get("updated_at") or utc_now())
    else:
        payload["updated_at"] = utc_now()
        write_json(path, payload, activation=True)
    return payload
