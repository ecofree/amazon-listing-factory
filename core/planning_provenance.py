"""Sealed per-role authorization evidence, independent of sibling parser diagnostics."""
from __future__ import annotations
from copy import deepcopy
from hashlib import sha256
from .io import read_json,write_json,file_sha256
from .paths import resolve_job_owned_path
from .planning_feedback import parse_object,verified_tool_decision,receipt_basis
from .planning_contract import apply_updates
from .planning_identity import consumed_source_ids,scoped_design_context
from .visual_design_kit_compiler import (bind_planner_response,canonical_draft,plan_key,validate_image_brief_draft,collect_brief_issues,project_edit_brief,_compile_display_copy)
from .status import input_revision_id

ORIGIN_SCHEMA='planner-origin-v1'


def saved_plan_snapshots(directory):
    for path in directory.glob('work-*/response-*.json'):
        try:snapshot=read_json(path)
        except (OSError,ValueError):continue
        if isinstance(snapshot,dict) and {'image_briefs','output_inventory'}<=snapshot.keys() and path.stem=='response-'+input_revision_id(snapshot):
            yield snapshot


def _payload(draft):
    return canonical_draft(draft)

def seal_initial(job,path,raw_path,basis,inventory,*,briefs_receipt=None):
    payload={'schema':ORIGIN_SCHEMA,'raw_path':raw_path.relative_to(job).as_posix(),'raw_sha256':file_sha256(raw_path),
             'basis':basis,'inventory':inventory}
    if briefs_receipt:payload['briefs_receipt']=briefs_receipt
    if not path.is_file():
        write_json(path,payload)
    elif read_json(path)!=payload:
        raise ValueError('Sealed initial planning inputs or original response changed')
    return {'kind':'initial','path':path.relative_to(job).as_posix(),'sha256':file_sha256(path)}


def initial_draft(job,origin,role):
    if origin.get('kind')!='initial':raise ValueError('Unknown initial planner origin')
    path=resolve_job_owned_path(job,origin['path'])
    if file_sha256(path)!=origin['sha256']:raise ValueError('Initial planner seal changed')
    receipt=read_json(path)
    if receipt.get('schema')!=ORIGIN_SCHEMA:raise ValueError('Unknown initial planner seal')
    for reference in receipt.get('source_receipts',[]):
        if file_sha256(resolve_job_owned_path(job,reference['path']))!=reference['sha256']:
            raise ValueError('The original receipt bound to the transcribed plan changed')
    raw=resolve_job_owned_path(job,receipt['raw_path'])
    content=raw.read_bytes()
    if sha256(content).hexdigest()!=receipt['raw_sha256']:raise ValueError('Initial raw planner response changed')
    data=bind_planner_response(initial_response(job,content.decode('utf-8-sig'),receipt.get('briefs_receipt')),receipt['inventory'],sources=receipt['basis'].get('sources',()))
    if role is None:return data,receipt['basis']
    rows=[r for r in data['image_briefs'] if isinstance(r,dict) and r.get('role')==role]
    if len(rows)!=1:raise ValueError('Initial planner role missing or repeated')
    return rows[0],receipt['basis']


def initial_response(job,text,briefs_receipt=None):
    data=parse_object(text)
    if not briefs_receipt:return data
    original=resolve_job_owned_path(job,briefs_receipt['path'])
    content=original.read_bytes()
    if sha256(content).hexdigest()!=briefs_receipt['sha256']:raise ValueError('Original role briefs changed')
    return {'family_art_direction':data.get('family_art_direction'),
            'image_briefs':parse_object(content.decode('utf-8-sig'))['image_briefs']}


def origin_design_context(job,origin,role):
    """Read the actual sealed input scope, not a mutable current-row claim."""
    if origin.get('kind')=='initial':_,basis=initial_draft(job,origin,role)
    elif origin.get('kind')=='tool':
        packet=origin['packet'];verified_tool_decision(job,packet,role=role,key=packet['key'])
        basis=receipt_basis(job,packet)
    else:raise ValueError('Unknown role authorization kind')
    return basis.get('design_context',{})


def effective_decision(context,decision,basis,*,category_id=''):
    if 'issue' in decision:raise ValueError('A protocol issue is not an executable decision')
    action=decision['action'];before=context['draft']
    if action=='accept':return deepcopy(before)
    if action=='supply_plan':
        row=decision['image_brief']
        return bind_planner_response({'image_briefs':[row]},[{'role':context['role'],'source_id':before['source_id']}],sources=basis.get('sources',()))['image_briefs'][0]
    if action=='patch_plan':
        changes=decision['field_updates']
        result=apply_updates(before,changes,context,decision.get('remove_fields',()))
        direction=result.get('image_direction',{})
        if (changes.get('visual_goal') and changes.get('product_sources') and
                direction['product_sources'][:1]!=before.get('image_direction',{}).get('product_sources',[])[:1]):
            for field in ('placement','supporting_view'):
                if field not in changes:direction.pop(field,None)
        return result
    raise ValueError('Decision does not contain a plan result')


def verify_role_origin(job,brief,origin,*,child,for_replanning=False,category_id='',planner=None):
    """Validate only the actual consumed role and its frozen execution context."""
    role=brief['role']
    if origin['kind']=='initial':
        expected,basis=initial_draft(job,origin,role)
    elif origin['kind']=='tool':
        packet=origin['packet'];context,decision=verified_tool_decision(job,packet,role=role,key=packet['key'])
        basis=receipt_basis(job,packet)
        if not for_replanning and context['content_id']!=plan_key(context['draft'],basis['art'],basis['sources'],basis['claims'],basis['design_references'],main_policy=basis['main_policy']):
            raise ValueError('Consumed planner context binds different content')
        expected=effective_decision(context,decision,basis)
    else:raise ValueError('Unknown role authorization kind')
    category_id=(basis.get('design_context') or {}).get('policy',{}).get('category_id') or category_id
    projected=project_edit_brief(expected,basis['sources'],basis['claims'],category_id=category_id)
    if _payload(projected)!=_payload(brief):
        if not for_replanning:
            raise ValueError('Ready brief differs from the consumed planner statement')
        # Compare published history to the actual immutable snapshot. New executable
        # fields come exclusively from the verified supplier decision and its evidence.
        stored=project_edit_brief(canonical_draft(brief),basis['sources'],basis['claims'],category_id=category_id)
        if _payload(stored)!=_payload(projected):
            if not planner or planner.get('role_origins',{}).get(role)!=origin:
                raise ValueError('Ready brief differs from the consumed planner statement and has no bound compiled receipt')
            path=resolve_job_owned_path(job,planner['response_path'])
            from .planning_journal import journal_path
            snapshot=read_json(path)
            if (not path.is_relative_to(journal_path(job,child).parent.resolve())
                    or input_revision_id(snapshot)!=planner['response_fingerprint']
                    or snapshot.get('family_art_direction')!=basis['art']
                    or [b for b in snapshot.get('image_briefs',[]) if b.get('role')==role]!=[brief]):
                raise ValueError('Historical brief differs from its compiled receipt')
        execution_brief = {**brief,**{k:deepcopy(projected[k]) for k in
                           ('retained_object_ids','image_direction','evidence_assessment')}}
        if 'display_copy' in projected:
            execution_brief['display_copy_contract']=_compile_display_copy(basis['sources'],projected['display_copy'],product_claims=basis['claims'])
        basis = {**basis, 'execution_brief':execution_brief}
    source=next(s for s in basis['sources'] if s['source_id']==brief['source_id'])
    from .image_reference_context import require_assigned_edit_original
    require_assigned_edit_original(brief,source,sources=basis['sources'])
    if not for_replanning:
        validate_image_brief_draft(expected,source,basis['art'],basis['sources'],category_id,
            product_claims=basis['claims'],design_references=basis['design_references'])
    if brief['evidence_assessment']['status']!='supported':raise ValueError('Unresolved evidence cannot be ready')
    # Historical evidence is bound by the sealed request, raw decision and exact
    # resulting payload above. Today's dependency hash must not rewrite that ID;
    # callers separately verify current facts, source bytes and saved output reuse.
    key=origin.get('content_id','') if for_replanning else plan_key(brief,basis['art'],basis['sources'],basis['claims'],basis['design_references'],main_policy=basis['main_policy'])
    if not isinstance(key,str) or len(key)!=64 or any(c not in '0123456789abcdef' for c in key):
        raise ValueError('Invalid frozen role content identity')
    if for_replanning and origin['kind']=='tool' and decision['action']=='accept' and key!=context['content_id']:
        if projected is expected or key!=plan_key(projected,basis['art'],basis['sources'],basis['claims'],basis['design_references'],main_policy=basis['main_policy']):
            raise ValueError('Frozen acceptance differs from its consumed content identity')
    if origin.get('content_id')!=key:raise ValueError('Frozen role content identity changed')
    return basis


def partial_patch_progress(before,after,source,basis,category_id):
    def issues(draft):
        return {(e['kind'],e['path'],e['message']) for e in collect_brief_issues(draft,source,basis['art'],basis['sources'],category_id,
            product_claims=basis['claims'],design_references=basis['design_references'])}
    return issues(after)<issues(before)


def prepare_pending_action(job,packet,current,basis,*,child,category_id='',replay=False):
    """Validate a saved proposal, not an approval or an execution authorization."""
    context,decision=verified_tool_decision(job,packet,role=current['role'],key=packet['key'])
    frozen=receipt_basis(job,packet)
    if scoped_design_context(frozen.get('design_context',{}),[current['role']])!=scoped_design_context(basis.get('design_context',{}),[current['role']]):
        raise ValueError('Saved proposal design inputs are stale')
    def identity(draft,inputs):
        return plan_key(draft,inputs['art'],inputs['sources'],inputs['claims'],inputs['design_references'],main_policy=inputs['main_policy'])
    before=identity(current,basis)
    if before!=context['content_id'] or identity(context['draft'],frozen)!=before:
        raise ValueError('Saved proposal input is stale')
    accepting=decision.get('action')=='accept'
    if decision.get('action') not in {'accept','patch_plan','supply_plan'} or accepting and not replay:
        raise ValueError('Saved decision cannot be executed in this context')
    after=effective_decision(context,decision,frozen,category_id=category_id)
    if identity(after,frozen)!=identity(after,basis):raise ValueError('Proposed target dependencies changed after the model response')
    source=next(s for s in basis['sources'] if s['source_id']==current['source_id'])
    try:
        validate_image_brief_draft(after,source,basis['art'],basis['sources'],category_id,
            product_claims=basis['claims'],design_references=basis['design_references'])
    except ValueError:
        if not (replay and decision['action']=='patch_plan' and partial_patch_progress(current,after,source,basis,category_id)):raise
    if after['evidence_assessment']['status']!='supported':raise ValueError('Unresolved evidence is not an executable proposal')
    if identity(after,basis)==before and not accepting:raise ValueError('No executable content changed')
    used=consumed_source_ids(current,basis['sources']) | consumed_source_ids(after or current,basis['sources'])
    for source in basis['sources']:
        if source['source_id'] in used and file_sha256(resolve_job_owned_path(job,source['source_path']))!=source['source_sha256']:
            raise ValueError('Source bytes changed after the proposal: '+source['source_id'])
    action={'packet':deepcopy(packet),'before_content':before,'operation_id':input_revision_id([packet['key'],decision])}
    if accepting:action['replay']=True
    if after is not None:action['after']=after
    return action,context
