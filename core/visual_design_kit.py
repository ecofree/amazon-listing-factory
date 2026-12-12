"""Visual planning from source evidence and durable role decisions."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor,as_completed
from contextvars import copy_context
from copy import deepcopy
import hashlib,json,os,re,time,uuid
from pathlib import Path
from threading import Lock

from .io import read_json,read_jsonl,write_json,write_jsonl,file_sha256,write_bytes_atomic
from .paths import resolve_job_owned_path
from .plugin import ProductPlugin
from .job import load_job
from .product_family import read_product_family,effective_product_facts,fact_resolutions
from .final_source_intents import selected_task_source_intents
from .run_scope import read_run_scope,requested_image_slots
from .required_role_policy import compiled_image_policy,required_role_policy,scope_image_policy,scoped_planning_art,authorized_staging_targets
from .status import input_revision_id,logical_task_id
from .progress_trace import record_progress
from .text_evidence import has_bad_encoding,us_measurement_text
from .vision_gemini_client import gemini_stream_generate,gemini_scope_identity
from .image_provider_common import ProviderQueueUnavailable
from .image_reference_context import source_usability,planning_reference_inputs,prepare_planning_references
from .image_task_inputs import (_misclassified_gallery_roles, _superseded_gallery_roles, initial_output_inventory, role_art_direction,
    output_inventory_extends, task_specs, visual_product_color, visual_variation_values)
from .design_reference_library import approved_design_references,brand_design_brief,design_reference_usage,design_reference_semantics
from .visual_semantics import source_fact_records,_attempt_trace
from .measurement_sources import claim_scope,statement_catalog,statement_anchors
from .planning_contract import (WIRE_VERSION,brief_schema,art_schema,obj,array,
    response_row_schema,compact_schema,field_specs,writable_fields,role_requirements,planner_guidance)
from .planning_identity import source_dependency,repair_key,journal_scope,consumed_source_ids,design_context as effective_design_context,scoped_design_context,work_design_context
from .planning_journal import PlanningJournal,PlanningJournalError,journal_path
from .planning_feedback import (request_planner_tool_decisions,recover_tool_decision,verified_tool_decision,
    parse_object,prepare_tool_request,review_source_ids)
from . import vision_gemini_client
from .planning_provenance import seal_initial,initial_draft,initial_response,verify_role_origin,effective_decision,prepare_pending_action,partial_patch_progress,origin_design_context,saved_plan_snapshots
from .visual_design_kit_compiler import (_INCLUDED_FIELDS,_available_claims,_compile_art_direction,cleaned_source_claims,
    bind_planner_response,brief_draft,plan_key,collect_brief_issues,
    compile_visual_design_kit_response,validate_compiled_visual_design_kit,project_edit_brief)

VISUAL_DESIGN_KIT_SCHEMA_VERSION='visual-design-kit-v21'
VISUAL_DESIGN_KIT_POLICY_VERSION='single-planner-family-design-v6'
VISUAL_DESIGN_KIT_ARTIFACT='visual_design_kits_v21.jsonl'
_ROW_FIELDS={'schema_version','policy_version','category_id','main_image_policy','child','source_reference','source_sha256',
 'child_facts_revision_id','input_revision_id','source_references','product_claims','approved_design_references',
 'family_design_id','visual_design_kit_id','family_art_direction','image_briefs','output_inventory','planner','source_coverage','design_context'}
_PLANNER_FIELDS={'provider','model','request_fingerprint','response_fingerprint','prompt_path','response_path',
 'initial_origin','role_origins','attempts','configured_clients'}


class VisualDesignKitError(RuntimeError):pass


def require_current_plan_contract(job,*,active_restoration=None,active_projection=None,children=()):
    from .image_tasks import require_settled_image_projection
    require_settled_image_projection(job,active=active_projection)
    pending={(path.parent.name,key) for path in (Path(job)/'reports/visual_design_kit_traces').glob('*/attempt_budget.json')
             if not children or path.parent.name in children
             for key,record in read_json(path).get('restorations',{}).items() if record.get('status')=='prepared'}
    if pending and pending!={active_restoration}:
        raise VisualDesignKitError('Unfinished local role restoration blocks execution; resume or explicitly cancel its original decision: '+str(sorted(pending)))


def _basis(art,sources,claims,refs,main_policy='',design_context=None):
    return {'art':deepcopy(art),'sources':deepcopy(sources),'claims':deepcopy(list(claims)),
        'design_references':deepcopy(list(refs or [])),'main_policy':main_policy,'design_context':deepcopy(design_context or {})}


def _coverage(sources,inventory):
    result=[]
    for source in sources:
        state=source_usability(source['observation']);roles=[r['role'] for r in inventory if r['source_id']==source['source_id']]
        result.append({'source_id':source['source_id'],'roles':roles,'status':
            'excluded_wrong_variant' if source['role']=='excluded_wrong_variant' else 'needs_source' if state['status']=='needs_source' else 'allocated' if roles else
            'reference_only' if source['role']=='reference_only' else 'unallocated',
            'reason_code':state['code']})
    return result


def preflight_planning_tasks(job_dir,plugin,selection):
    """Read-only selection within the current RunScope and design."""
    if selection is None:return None
    if not isinstance(selection,(list,tuple)) or not selection:raise ValueError('Planning selection must be a nonempty list')
    job=Path(job_dir).resolve();scope=set(read_run_scope(job)['selected_children']);previous=_read_previous(job,plugin.category_id)
    policy=compiled_image_policy(plugin)
    context=effective_design_context(policy,brand_design_brief(job));selected={};seen=set()
    for item in selection:
        if not isinstance(item,dict) or set(item)-{'revision_note'}!={'child','role','visual_design_kit_id'} or any(not isinstance(v,str) or not v.strip() for v in item.values()):
            raise ValueError('Planning selection requires child, role and visual_design_kit_id')
        child,role=item['child'],item['role'];row=previous.get(child)
        if child not in scope or not row or row['visual_design_kit_id']!=item['visual_design_kit_id']:
            raise ValueError('Planning selection has a stale/missing child contract or is outside RunScope')
        if (child,role) in seen or role not in {b['role'] for b in row['image_briefs']}:raise ValueError('Duplicate or unknown planning role')
        seen.add((child,role));selected.setdefault(child,set()).add(role)
    children = {c['asin']: c for c in read_product_family(job, fact_children=set(selected))['family']['children']}
    intents = _intents_by_child(job, plugin, children=set(selected))
    reviews = {(item['child'],item['role']) for item in selection if item.get('revision_note')}
    for child, roles in selected.items():
        row=previous[child];manifest=_source_manifest(_ordered_sources(intents.get(child,[])),job=job)
        claims = compact_product_claims(children[child], previous=row, job=job, category_id=plugin.category_id)
        refs = approved_design_references(job, child)
        for brief in row['image_briefs']:
            role = brief['role']
            if role not in roles:continue
            art, main = row['family_art_direction'], row['main_image_policy']
            if scoped_design_context(row['design_context']) == scoped_design_context(context) and main == policy['main_image_policy']:
                original_key = plan_key(brief,art,row['source_references'],row['product_claims'],row['approved_design_references'],main_policy=main)
                if original_key == plan_key(brief,art,manifest,claims,refs,main_policy=main):
                    continue
                if (child,role) in reviews and _recovered_ready_role(job,row,brief,sources=manifest,claims=claims,refs=refs,policy=policy,child_row=children[child]):
                    continue
            raise ValueError(f'Scoped repair cannot change the consumed facts, observations or shared design for {child}/{role}')
    return selected


def _initial_plan_key(inputs):
    return input_revision_id({'wire_version':WIRE_VERSION,
        **{k:v for k,v in inputs.items() if k not in {'sources','refs'}},
        'sources':[source_dependency(s) for s in inputs['sources']],
        'refs':[design_reference_semantics(r) for r in inputs['refs']]})


def _initial_directions(text, inputs, category, *, job=None, briefs_receipt=None):
    raw = bind_planner_response(initial_response(job,text,briefs_receipt),inputs['inventory'],sources=inputs['sources'])
    art = _compile_art_direction(raw.get('family_art_direction'),category_id=category,sources=inputs['sources'])
    # Product lighting comes from the edit base. Each scene owns its surroundings.
    raw['family_art_direction'] = {**art,'photography_direction':{**art['photography_direction'],'lighting':'role'}}
    return raw


def _original_initial_inputs(job, request, current, current_key):
    """Reuse the paid initial plan after source annotation changes on the same photographs."""
    context=request['context']
    if context.get('initial_key')==current_key:
        return current
    if not context.get('initial_inputs_path'):
        return None
    path=resolve_job_owned_path(job,context['initial_inputs_path'])
    if file_sha256(path)!=context['initial_inputs_sha256']:
        raise VisualDesignKitError('Original initial planning inputs changed')
    original=read_json(path)
    if _initial_plan_key(original)!=context['initial_key']:
        raise VisualDesignKitError('Original initial planning input identity changed')
    for key in ('claims','main_policy','facts'):
        if original[key]!=current[key]:
            return None
    roles=[slot['role'] for slot in current['inventory']]
    if scoped_design_context(original['design_context'],roles)!=scoped_design_context(current['design_context'],roles):
        return None
    if [design_reference_semantics(r) for r in original['refs']]!=[design_reference_semantics(r) for r in current['refs']]:
        return None
    if {s['source_id']:s['source_sha256'] for s in original['sources']}!={s['source_id']:s['source_sha256'] for s in current['sources']}:
        return None
    return original


def build_visual_design_kits(*,job_dir,plugin:ProductPlugin,config_path='',workers=4,attempt_id='',deadline_monotonic=None,planning_tasks=None,work_children=(),required_only=False,work_roles=()):
    job=Path(job_dir).resolve()
    execution=preflight_planning_tasks(job,plugin,planning_tasks)
    from .run_scope import execution_children
    selected=execution_children(job,work_children)
    if execution is not None:selected=selected.intersection(execution)
    family=read_product_family(job,fact_children=selected)
    require_current_plan_contract(job,children=selected)
    role_policy=required_role_policy(plugin)
    requested_roles=requested_image_slots(read_run_scope(job),role_policy.counts)
    children=[c for c in family['family']['children'] if c['asin'] in selected and (execution is None or c['asin'] in execution)]
    policy=compiled_image_policy(plugin);intents=_intents_by_child(job,plugin,children=selected)
    stored_path=job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT
    stored_rows=read_jsonl(stored_path) if stored_path.is_file() else []
    previous=_read_previous(job,plugin.category_id,rows=stored_rows)
    # Keep stale contracts in the canonical artifact as historical evidence until
    # that child is rebuilt. They are excluded from current consumers below.
    committed={row['child']:row for row in stored_rows};lock=Lock();result={};failures=[]
    def build_one(child):
        asin=str(child['asin']);deadline=deadline_monotonic if deadline_monotonic is not None else time.monotonic()+300
        sources=_ordered_sources(intents.get(asin,[]));cached=previous.get(asin)
        chosen=set(work_roles) if work_roles else None if execution is None else execution[asin]
        preserved={b['role']:deepcopy(b) for b in (cached or {}).get('image_briefs',[])
                   if required_only and chosen is None or chosen is not None and b['role'] not in chosen}
        if not sources:return asin,None,[_failure(asin,'No registered source inventory',terminal=True)]
        manifest=_source_manifest(sources,job=job)
        claims=compact_product_claims(child,previous=cached,job=job,category_id=plugin.category_id);refs=approved_design_references(job,asin)
        inventory=initial_output_inventory(sources,previous=cached,statement_sources=statement_anchors(claims),
                                           requested_counts=role_policy.counts,requested_roles=requested_roles,job=job)
        if not inventory:
            return asin,None,[_failure(asin,'needs_source: no requested gallery role remains applicable',terminal=True)]
        context=effective_design_context(policy,brand_design_brief(job))
        notes={item['role']:item['revision_note'] for item in planning_tasks or ()
               if item['child']==asin and item.get('revision_note')}
        restored_roles={};anchors={row['role']:row['source_id'] for row in inventory}
        if cached:
            stale = _misclassified_gallery_roles(cached['output_inventory'], manifest, statement_anchors(claims),briefs=cached['image_briefs'])
            preserved = {r:b for r,b in preserved.items() if r not in stale and anchors.get(r) == b['source_id']}
            for brief in cached['image_briefs']:
                if brief['role'] in stale or anchors.get(brief['role'])!=brief['source_id']:continue
                basis=_recovered_ready_role(job,cached,brief,sources=manifest,claims=claims,refs=refs,policy=policy,child_row=child)
                if basis and _review_seen(job,brief['role'],cached['planner']['role_origins'][brief['role']],notes):
                    restored_roles[brief['role']]={'brief':deepcopy(brief),'basis':basis,
                        'origin':deepcopy(cached['planner']['role_origins'][brief['role']])}
        needs_initial=not cached or scoped_design_context(cached.get('design_context'))!=scoped_design_context(context)
        if cached and not needs_initial:
            try:
                cached_art = _compile_art_direction(cached['family_art_direction'], category_id=plugin.category_id,
                    sources=manifest, recorded_policy=cached['design_context']['policy'])
            except ValueError:needs_initial=True
        if not planning_reference_inputs(manifest):
            return asin,cached,[_failure(asin,'needs_source: no usable classified source',terminal=True)]
        path=journal_path(job,asin)
        if cached and not path.is_file():return asin,cached,[_failure(asin,'Original planning journal missing',terminal=True)]
        journal=PlanningJournal(path,child=asin,scope_key=journal_scope(job,asin),initialize=not bool(cached))
        if not needs_initial and cached_art==cached['family_art_direction'] and inventory==cached['output_inventory'] and notes.keys()<=restored_roles.keys() and all(b['status']=='ready' for b in cached['image_briefs']) and visual_design_kit_row_current(job,plugin,asin,cached,child_row=child,sources=sources,policy=policy):
            return asin,cached,[]
        journal.reconcile_requests(job,roles=chosen);state=journal.read()
        # An earlier partial projection can omit a paid role whose accepted origin
        # is still indexed by this child's journal. Recover it before dispatch.
        pending={b['role']:state['roles'].get(b['role'],{}) for b in (cached or {}).get('image_briefs',[]) if b['status']=='pending'}
        pending={role:s['origin'] for role,s in pending.items() if s.get('phase')=='ready' and s.get('origin')
                 and not (s.get('pending_action') or s.get('dispatch_context')) and _review_seen(job,role,s['origin'],notes)}
        if pending:
            for snapshot in saved_plan_snapshots(path.parent):
                for b in snapshot['image_briefs']:
                    role=b['role']
                    if role not in pending or b['status']!='ready' or anchors.get(role)!=b['source_id']:continue
                    origin=pending[role]
                    basis=_recovered_ready_role(job,cached,b,origin=origin,sources=manifest,claims=claims,refs=refs,policy=policy,child_row=child)
                    if basis:
                        restored_roles[role]={'brief':b,'basis':basis,'origin':origin};pending.pop(role)
                if not pending:break
        trace=path.parent/('work-'+uuid.uuid4().hex);trace.mkdir(parents=True,exist_ok=False)
        initial_roles=chosen or set(requested_roles or ())
        initial_anchors={slot['source_id'] for slot in inventory
                         if (not initial_roles and not required_only) or slot['role'] in initial_roles or '_' not in slot['role']}
        prompt=visual_design_kit_prompt(plugin,compact_product_facts(child),policy,manifest,refs,context['brand_brief'],output_inventory=inventory,product_claims=claims,anchors=initial_anchors)
        (trace/'request.txt').write_text(prompt,encoding='utf-8');revision,facts_revision=_kit_input_revision(child=child,policy=policy,sources=sources,planner_prompt=prompt)
        attempts=[];origin=(cached or {}).get('planner',{}).get('initial_origin');author=(cached or {}).get('planner',{});last=cached
        initial_inputs={'sources':manifest,'claims':claims,'inventory':inventory,'refs':refs,
                        'main_policy':policy['main_image_policy'],'facts':compact_product_facts(child),'design_context':context}
        initial_key=_initial_plan_key(initial_inputs)
        saved_plan=None;output_tokens=min(32768,max(8192,1400*len(inventory)))
        briefs_receipt=None
        if needs_initial:
            for identity,request in reversed(list(state['requests'].items())):
                if request['kind']!='plan':continue
                if request.get('recovery_issue') or (request.get('resolution') or {}).get('consumed_by'):continue
                original_inputs=_original_initial_inputs(job,request,initial_inputs,initial_key)
                if original_inputs is None:continue
                previous_trace=resolve_job_owned_path(job,request['context']['trace']);original=previous_trace/'provider_response.txt'
                events=read_json(previous_trace/'attempts.json') if (previous_trace/'attempts.json').is_file() else []
                limited=next((e for e in reversed(events) if e.get('status')=='output_limit'),None)
                if limited:
                    if int(limited.get('max_output_tokens') or 0)>=32768:raise PlanningJournalError('Initial plan exhausted output capacity; no unchanged automatic repeat')
                    output_tokens=max(output_tokens,min(32768,2*int(limited.get('max_output_tokens') or 0)))
                received=next((e for e in reversed(events) if e.get('status')=='success' and e.get('response_path')),None)
                if not original.is_file() and received:
                    write_bytes_atomic(original,resolve_job_owned_path(job,previous_trace/received['response_path']).read_bytes())
                text=original.read_text(encoding='utf-8') if original.is_file() else None
                if text is not None:
                    briefs_receipt=request['context'].get('briefs_receipt')
                    if request.get('semantic_error') and not briefs_receipt:
                        try:
                            parsed=bind_planner_response(parse_object(text),original_inputs['inventory'])
                        except ValueError:
                            prompt+='\nCorrect the prior invalid initial response: '+request['semantic_error']
                            break
                        if not parsed['image_briefs']:
                            break
                    saved_plan=(identity,previous_trace,text,events,original_inputs)
                    break
        def persist(compiled):
            nonlocal last
            snapshot=deepcopy(compiled);response_hash=input_revision_id(snapshot);response=trace/('response-'+response_hash+'.json')
            states=journal.read()['roles'];origins={b['role']:states[b['role']]['origin'] for b in snapshot['image_briefs'] if b['status']=='ready' and states.get(b['role'],{}).get('origin')}
            for b in snapshot['image_briefs']:
                role=b['role']
                if b['status']=='ready' and (role in preserved or role not in origins):
                    origins[role]=deepcopy(restored_roles[role]['origin'] if role in restored_roles else cached['planner']['role_origins'][role])
            anchor=next((s for s in manifest if s['source_id']==inventory[0]['source_id']),manifest[0])
            # Keep the identifier on an issued child receipt when resuming that same plan.
            art_id=(cached['family_design_id'] if cached and cached['planner']['initial_origin']==origin else
                    input_revision_id({'child':asin,'art':snapshot['family_art_direction']}))
            row={'schema_version':VISUAL_DESIGN_KIT_SCHEMA_VERSION,'policy_version':VISUAL_DESIGN_KIT_POLICY_VERSION,
                'category_id':plugin.category_id,'main_image_policy':policy['main_image_policy'],'child':asin,
                'source_reference':anchor['source_path'],'source_sha256':anchor['source_sha256'],'source_references':manifest,
                'product_claims':claims,'approved_design_references':refs,'child_facts_revision_id':facts_revision,'input_revision_id':revision,
                'family_design_id':art_id,'design_context':deepcopy(context),'visual_design_kit_id':_kit_identity(art_id,policy['main_image_policy'],manifest,claims,refs,snapshot,context),
                **snapshot,'source_coverage':_coverage(manifest,snapshot['output_inventory']),
                'planner':{'provider':author['provider'],'model':author['model'],'request_fingerprint':file_sha256(trace/'request.txt'),
                    'response_fingerprint':response_hash,'prompt_path':(trace/'request.txt').relative_to(job).as_posix(),'response_path':response.relative_to(job).as_posix(),
                    'initial_origin':origin,'role_origins':origins,'attempts':deepcopy(attempts),'configured_clients':gemini_scope_identity('visual_planning')}}
            with lock:
                _commit_plan_snapshot(job,row,snapshot,response,[committed[k] for k in sorted(committed)])
                committed[asin]=row
            last=row;record_progress(job,'visual_design_kit_persisted',child=asin,input_revision=revision,phase='typed_work',
                ready_briefs=sum(b['status']=='ready' for b in snapshot['image_briefs']),total_briefs=len(snapshot['image_briefs']))
        try:
            if not needs_initial:
                raw={'family_art_direction':cached_art,'image_briefs':[brief_draft(b) for b in cached['image_briefs']]}
            else:
                original_inputs=initial_inputs
                while True:
                    if saved_plan:identity,trace,text,attempts,original_inputs=saved_plan
                    if not saved_plan:
                        paths=prepare_planning_references(job,manifest,trace/'references',deadline_monotonic=deadline,anchors=initial_anchors)
                        packet=trace/'initial_inputs.json'
                        write_json(packet,original_inputs)
                        def invoke(identity,dispatch,provider):
                            (dispatch/'request.txt').write_text(prompt,encoding='utf-8')
                            def observe(event):
                                if event.get('event')=='request_count':journal.physical(identity,event['physical_request_count'])
                                if event.get('status'):record_progress(job,'visual_design_kit_provider_attempt',child=asin,provider=event.get('provider',''),model=event.get('model',''),status=event.get('status'))
                            _,record=_attempt_trace(dispatch/'attempts.json',observer=observe)
                            return gemini_stream_generate(prompt,paths,client_scope='visual_planning',attempts=1,
                                preferred_client_name=provider,deadline_monotonic=deadline,max_output_tokens=output_tokens,
                                attempt_observer=record,request_id='visual-plan:'+identity)
                        identity,trace,text=journal.execute_request('plan',job=job,trace=trace,context={
                            **({'briefs_receipt':briefs_receipt} if briefs_receipt else {}),
                            'initial_key':_initial_plan_key(original_inputs),'initial_inputs_path':packet.relative_to(job).as_posix(),
                            'initial_inputs_sha256':file_sha256(packet)},invoke=invoke)
                        attempts=read_json(trace/'attempts.json')
                    raw_path=trace/'provider_response.txt'
                    if not raw_path.is_file():
                        write_bytes_atomic(raw_path,text.encode('utf-8'))
                    elif raw_path.read_text(encoding='utf-8')!=text.replace('\r\n','\n').replace('\r','\n'):
                        raise VisualDesignKitError('Original initial planning response changed')
                    journal.settle(identity,result_path=raw_path.relative_to(job).as_posix())
                    try:
                        raw=_initial_directions(text,original_inputs,plugin.category_id,job=job,briefs_receipt=briefs_receipt)
                        art=raw['family_art_direction']
                    except ValueError as exc:
                        journal.semantic_error(identity,exc)
                        if briefs_receipt:raise
                        rows=bind_planner_response(parse_object(text),original_inputs['inventory'])['image_briefs']
                        if not rows:raise
                        briefs_receipt={'path':raw_path.relative_to(job).as_posix(),'sha256':file_sha256(raw_path)}
                        requested = [slot['role'] for slot in original_inputs['inventory']]
                        targets=authorized_staging_targets(scope_image_policy(policy, requested),original_inputs['sources'])
                        prompt=('Correct only family_art_direction for this child. Saved role briefs will be used verbatim. '
                                'Return an object containing family_art_direction matching this schema. '
                                'Choose only eligible non-sold staging targets. An empty palette is allowed.\n'
                                +json.dumps({'schema':art_schema(targets),'proposed':parse_object(text).get('family_art_direction'),
                                             'issue':str(exc),'child':original_inputs['facts']},ensure_ascii=False))
                        trace=path.parent/('work-'+uuid.uuid4().hex);trace.mkdir()
                        saved_plan=None
                        continue
                    break
                origin=seal_initial(job,trace/'initial_seal.json',raw_path,_basis(
                    art,original_inputs['sources'],original_inputs['claims'],original_inputs['refs'],
                    original_inputs['main_policy'],original_inputs['design_context']),original_inputs['inventory'],briefs_receipt=briefs_receipt)
                if original_inputs is not initial_inputs:
                    anchors={s['role']:s['source_id'] for s in inventory}
                    latest={s['source_id']:s for s in manifest}
                    original={s['source_id']:s for s in original_inputs['sources']}
                    raw['image_briefs']=[b for b in raw['image_briefs']
                        if b.get('source_id') and anchors.get(b['role'])==b['source_id']
                        and all(s in original and s in latest and source_dependency(original[s],brief=b)==source_dependency(latest[s],brief=b)
                                for s in consumed_source_ids(b,original_inputs['sources']))]
                author=next((a for a in reversed(attempts) if a.get('status')=='success'),{})
                if not author.get('provider') or not author.get('model'):raise VisualDesignKitError('Planner response lacks provider/model provenance')
            if needs_initial:journal.bind_design(input_revision_id(context))
            compiled=_finish_image_briefs(raw,source_manifest=manifest,category_id=plugin.category_id,output_inventory=inventory,
                main_policy=policy['main_image_policy'],job=job,child=asin,product_claims=claims,trace_dir=trace,
                deadline_monotonic=deadline,design_references=refs,journal=journal,initial_origin=origin,checkpoint=persist,
                design_context=context,restored_roles=restored_roles,role_selection=chosen,preserved_briefs=preserved,review_notes=notes,
                required_counts=role_policy.counts if required_only else None,prior_origins=(cached or {}).get('planner',{}).get('role_origins',{}))
            persist(compiled);write_json(trace/'reference_usage.json',design_reference_usage(job,refs,compiled['image_briefs']))
            return asin,last,[]
        except Exception as exc:
            record_progress(job,'visual_design_kit_failed',child=asin,error=f'{type(exc).__name__}: {exc}'[:1000])
            return asin,last,[_failure(asin,exc,revision=revision,terminal=True)]
    try:
        cap=max(1,min(4,int(os.environ.get('AMAZON_FACTORY_VISUAL_PLANNER_WORKERS') or 2)))
    except ValueError:cap=2
    with ThreadPoolExecutor(max_workers=max(1,min(workers or cap,cap,len(children) or 1))) as pool:
        futures={pool.submit(copy_context().run,build_one,c):c['asin'] for c in children}
        for future in as_completed(futures):
            asin=futures[future]
            try:_,row,issues=future.result()
            except Exception as exc:row,issues=None,[_failure(asin,exc,terminal=True)]
            if row:result[asin]=row
            failures.extend(issues)
    return {'schema_version':VISUAL_DESIGN_KIT_SCHEMA_VERSION,'children':result,'tasks':list(result.values()),'failures':failures}


def _commit_plan_snapshot(job,row,snapshot,response,rows):
    """The single canonical kit writer, also used by explicit local restoration."""
    validate_visual_design_kit_row(row,row['category_id'],job_dir=job)
    if response.is_file() and read_json(response)!=snapshot:raise VisualDesignKitError('Immutable plan snapshot changed')
    if not response.is_file():write_json(response,snapshot)
    if not _planner_trace_current(job,row):raise VisualDesignKitError('Plan snapshot provenance is not current')
    merged={r['child']:r for r in rows};merged[row['child']]=row
    write_jsonl(job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT,[merged[k] for k in sorted(merged)],activation=True)


def _restoration_ref(job,reference,*,within=None):
    if (not isinstance(reference,dict) or set(reference)!={'path','sha256'}
            or not isinstance(reference['path'],str) or not reference['path'] or Path(reference['path']).is_absolute()
            or not isinstance(reference['sha256'],str) or not re.fullmatch('[0-9a-f]{64}',reference['sha256'])):
        raise ValueError('Restoration requires job-relative immutable artifact references')
    path=resolve_job_owned_path(job,reference['path'])
    if within is not None and not path.is_relative_to(within.resolve()):raise ValueError('Restoration evidence belongs to another child')
    if not path.is_file() or path.stat().st_size>16*1024*1024:raise ValueError('Restoration artifact missing or too large')
    raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=reference['sha256']:raise ValueError('Restoration evidence SHA changed')
    return path,raw


def _indexed_role_origin(row,state,role,origin):
    indexed=[row['planner']['role_origins'].get(role),state['roles'].get(role,{}).get('origin')]
    indexed += [entry.get('roles',{}).get(role,{}).get('origin') for entry in state.get('design_history',[])]
    return origin in indexed


def _prepare_role_restoration(job,plugin,request,*,before_rows=None,before_sha=None,active_restoration=None):
    from .candidate_state import production_candidate_error
    from .production_batch import production_revision
    if (not isinstance(request,dict) or set(request)!={'child','role','expected_kit_id','snapshot','origin','candidate'}
            or any(not isinstance(request[k],str) or not request[k] for k in ('child','role','expected_kit_id'))
            or not isinstance(request['origin'],dict)):
        raise ValueError('Invalid explicit role restoration request')
    child,role=request['child'],request['role'];require_current_plan_contract(job,active_restoration=active_restoration,children={child})
    if child not in set(read_run_scope(job)['selected_children']):raise ValueError('Restoration child is outside RunScope')
    artifact=job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT
    rows=read_jsonl(artifact) if before_rows is None else before_rows
    plans=_read_previous(job,plugin.category_id,rows=rows);row=plans.get(child)
    if not row or row['visual_design_kit_id']!=request['expected_kit_id']:raise ValueError('Restoration current kit identity changed')
    matches=[b for b in row['image_briefs'] if b['role']==role]
    if len(matches)!=1 or matches[0]['status']!='pending':raise ValueError('Explicit restoration requires one current pending role')
    journal=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child),initialize=False);state=journal.read()
    slot=state['roles'].get(role,{})
    if slot.get('pending_action') or slot.get('dispatch_context') or slot.get('phase') in {'dispatched','pending_execution'}:
        raise ValueError('Resolve the active role operation before restoring a prior contract')
    _,raw=_restoration_ref(job,request['snapshot'],within=journal.path.parent);saved=json.loads(raw.decode('utf-8-sig'))
    if (not isinstance(saved,dict) or set(saved)!={'family_art_direction','image_briefs','output_inventory'}
            or not isinstance(saved['image_briefs'],list) or not isinstance(saved['output_inventory'],list)
            or any(not isinstance(r,dict) for r in saved['image_briefs']+saved['output_inventory'])):
        raise ValueError('Not a current compiled plan snapshot')
    old=[b for b in saved['image_briefs'] if b.get('role')==role]
    if len(old)!=1 or old[0].get('status')!='ready':raise ValueError('Saved snapshot does not contain a ready role')
    brief=deepcopy(old[0]);origin=deepcopy(request['origin'])
    if not _indexed_role_origin(row,state,role,origin):raise ValueError('Original consumed authorization is not indexed in this child journal')
    origin_path=origin.get('path') if origin.get('kind')=='initial' else origin.get('packet',{}).get('response_path')
    if not origin_path or not resolve_job_owned_path(job,origin_path).is_relative_to(journal.path.parent.resolve()):
        raise ValueError('Original authorization belongs to another child')
    basis=verify_role_origin(job,brief,origin,child=child,for_replanning=True,planner=row.get('planner'))
    if saved['family_art_direction']!=row['family_art_direction'] or basis['art']!=saved['family_art_direction']:
        raise ValueError('Saved role belongs to another shared design')
    old_allocation=[r for r in saved['output_inventory'] if r['role']==role]
    if old_allocation!=[r for r in row['output_inventory'] if r['role']==role]:raise ValueError('Saved role allocation changed')
    child_row=next(c for c in read_product_family(job)['family']['children'] if c['asin']==child)
    sources=_source_manifest(_ordered_sources(_intents_by_child(job,plugin).get(child,[])),job=job)
    claims=compact_product_claims(child_row,previous=row,job=job,category_id=plugin.category_id);refs=approved_design_references(job,child);policy=compiled_image_policy(plugin)
    if claim_scope(claims)!=claim_scope(row['product_claims']) or refs!=row['approved_design_references']:
        raise ValueError('Shared facts/references changed; do not expand a one-role restoration')
    prior={s['source_id']:s for s in row['source_references']};current={s['source_id']:s for s in sources}
    changed={key for key in prior.keys()|current.keys() if prior.get(key)!=current.get(key)}
    used=consumed_source_ids(brief,basis['sources'])
    if changed-used or any(changed & consumed_source_ids(b,row['source_references']) for b in row['image_briefs'] if b['role']!=role):
        raise ValueError('Source changes affect unselected roles; explicit wider reconciliation is required')
    _,candidate_bytes=_restoration_ref(job,request['candidate']);candidate=json.loads(candidate_bytes.decode('utf-8-sig'))
    if not isinstance(candidate,dict) or production_candidate_error(candidate):raise ValueError('Diagnostic output cannot restore a production role')
    try:
        valid=_role_basis_matches_current(job,row,brief,basis,sources=sources,claims=claims,refs=refs,
            policy=policy,child_row=child_row,candidate_ref=request['candidate'])
    except Exception as exc:raise ValueError('Saved candidate cannot prove the current contract: '+str(exc)) from exc
    if not valid:raise ValueError('Original acceptance does not match current facts, sources, correction or design')
    brief['source_intent_revision_id']=current[brief['source_id']]['input_revision_id']
    proof={'request':deepcopy(request),'before_artifact_sha256':before_sha or file_sha256(artifact),
        'journal_basis':journal.restoration_basis(state),'code_revision':production_revision(),
        'current_inputs':input_revision_id({'sources':sources,'claims':claims,'references':refs,'policy':policy,'facts':compact_product_facts(child_row)}),
        'candidate_sha256':candidate['candidate_sha256']}
    digest=input_revision_id(proof);directory=journal.path.parent/('restore-'+digest)
    snapshot={'family_art_direction':deepcopy(row['family_art_direction']),
        'image_briefs':[brief if b['role']==role else deepcopy(b) for b in row['image_briefs']],
        'output_inventory':deepcopy(row['output_inventory'])}
    proposed=deepcopy(row);proposed.update(snapshot,source_references=sources,product_claims=claims)
    # Audit revision for this local decision, never a new model request/acceptance ID.
    proposed['input_revision_id']=digest
    proposed['child_facts_revision_id']=input_revision_id({'facts':compact_product_facts(child_row),'claims':compact_product_claims(child_row)})
    proposed['planner']['role_origins'][role]=origin
    proposed['planner'].update(response_path=(directory/'response.json').relative_to(job).as_posix(),response_fingerprint=input_revision_id(snapshot))
    proposed['visual_design_kit_id']=_kit_identity(proposed['family_design_id'],proposed['main_image_policy'],sources,claims,refs,snapshot,proposed['design_context'])
    proposed['source_coverage']=_coverage(sources,proposed['output_inventory'])
    validate_visual_design_kit_row(proposed,plugin.category_id,job_dir=job)
    after=sorted([proposed if r['child']==child else r for r in rows],key=lambda r:r['child'])
    serialized=''.join(json.dumps(r,ensure_ascii=False,sort_keys=True)+'\n' for r in after).replace('\n',os.linesep).encode('utf-8')
    target=deepcopy(slot);target.update(phase='ready',origin=origin,draft=brief_draft(brief),issue={})
    for field in ('pause','prepared_work','retry_packet','acceptance'):target.pop(field,None)
    return {'proof':proof,'proposal_sha256':digest,'row':proposed,'snapshot':snapshot,'rows':rows,'slot':target,
        'after_artifact_sha256':hashlib.sha256(serialized).hexdigest(),'directory':directory,'journal':journal}


def restore_role_contract(job_dir,plugin,request,*,apply=False,decision_id='',reason='',proposal_sha256=''):
    """Explicit, zero-network recovery of one pending role from an exact saved acceptance."""
    from .status import job_run_lock
    from .io import write_bytes_atomic
    job=Path(job_dir).resolve()
    def result(status,plan):
        return {'status':status,'child':request['child'],'role':request['role'],'proposal_sha256':plan['proposal_sha256'],
            'kit_id':plan['row']['visual_design_kit_id'],'candidate_sha256':plan['proof']['candidate_sha256'],
            'requests_sent':0,'quality_changed':False,'next_action':'project_tasks_and_prompts_with_existing_owners'}
    if not apply:return result('preview',_prepare_role_restoration(job,plugin,request))
    if (not isinstance(decision_id,str) or not 1<=len(decision_id.strip())<=128
            or not isinstance(reason,str) or not 1<=len(reason.strip())<=2000
            or not isinstance(proposal_sha256,str) or not re.fullmatch('[0-9a-f]{64}',proposal_sha256)):
        raise ValueError('Applying restoration needs a preview hash, decision ID and reason')
    with job_run_lock(job):
        child=request.get('child','') if isinstance(request,dict) else ''
        if child not in set(read_run_scope(job)['selected_children']):raise ValueError('Restoration child outside RunScope')
        journal=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child),initialize=False)
        fingerprint=input_revision_id({'request':request,'proposal':proposal_sha256,'reason':reason})
        existing=journal.read().get('restorations',{}).get(decision_id)
        if existing and existing['request_fingerprint']!=fingerprint:raise ValueError('Restoration decision ID reused with different content')
        if existing and existing['status']=='completed':
            return {**existing['result'],'status':'already_restored','currentness_not_reasserted':True}
        if existing and existing['status']=='cancelled':raise ValueError('Restoration was cancelled; use a fresh preview and decision ID')
        artifact=job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT
        if existing:
            _,backup=_restoration_ref(job,existing['backup'],within=journal.path.parent)
            rows=[json.loads(line) for line in backup.decode('utf-8-sig').splitlines() if line.strip()]
            plan=_prepare_role_restoration(job,plugin,request,before_rows=rows,before_sha=existing['backup']['sha256'],active_restoration=(child,decision_id))
            if file_sha256(artifact) not in {existing['backup']['sha256'],plan['after_artifact_sha256']}:
                raise ValueError('Canonical plan changed during unfinished restoration')
        else:
            plan=_prepare_role_restoration(job,plugin,request);backup=artifact.read_bytes()
        if plan['proposal_sha256']!=proposal_sha256:raise ValueError('Restoration proposal or current evidence changed; refresh preview')
        backup_path=plan['directory']/'before.jsonl';backup_ref={'path':backup_path.relative_to(job).as_posix(),'sha256':plan['proof']['before_artifact_sha256']}
        if backup_path.exists():_restoration_ref(job,backup_ref)
        else:write_bytes_atomic(backup_path,backup)
        event={'role':request['role'],'request_fingerprint':fingerprint,'proposal_sha256':proposal_sha256,
            'proof':plan['proof'],'reason':reason,'backup':backup_ref,
            'after_artifact_sha256':plan['after_artifact_sha256'],'result':result('restored',plan)}
        journal.prepare_restoration(decision_id,event,expected_basis=plan['proof']['journal_basis'])
        response=resolve_job_owned_path(job,plan['row']['planner']['response_path'])
        _commit_plan_snapshot(job,plan['row'],plan['snapshot'],response,plan['rows'])
        if file_sha256(artifact)!=plan['after_artifact_sha256']:raise ValueError('Canonical restoration write differs from proposal')
        journal.finish_restoration(decision_id,plan['slot'])
        return event['result']


def cancel_role_restoration(job_dir,*,child,decision_id,expected_artifact_sha256,reason):
    """Abort only a prepared local transaction; never cancel/settle a remote request."""
    from .status import job_run_lock
    from .io import write_bytes_atomic
    job=Path(job_dir).resolve()
    if not isinstance(reason,str) or not reason.strip():raise ValueError('Explicit cancellation reason required')
    with job_run_lock(job):
        if child not in set(read_run_scope(job)['selected_children']):raise ValueError('Child outside RunScope')
        journal=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child),initialize=False)
        record=journal.read().get('restorations',{}).get(decision_id)
        if not record or record['status']!='prepared':raise ValueError('Only an unfinished local restoration can be cancelled')
        artifact=job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT;actual=file_sha256(artifact)
        if actual!=expected_artifact_sha256 or actual not in {record['backup']['sha256'],record['after_artifact_sha256']}:
            raise ValueError('Current plan changed; cancellation cannot overwrite unrelated work')
        _,backup=_restoration_ref(job,record['backup'],within=journal.path.parent)
        if actual!=record['backup']['sha256']:write_bytes_atomic(artifact,backup)
        journal.cancel_restoration(decision_id,reason=reason)
        return {'status':'cancelled','child':child,'decision_id':decision_id,'requests_sent':0,'remote_requests_changed':False}


def adopt_planner_proposal(job_dir,*,child,role,response_path,response_sha256,key,authorization_id,reason):
    """Queue one sealed decision for the existing scheduler to recheck, not approve."""
    from .plugin import load_plugin
    from .status import job_run_lock
    job=Path(job_dir).resolve();require_current_plan_contract(job)
    with job_run_lock(job):
        journal=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child),initialize=False)
        state=journal.read();expected={'role':role,'response_path':response_path,'response_sha256':response_sha256,'key':key,'reason':reason}
        prior=next((e for e in state.get('operation_authorizations',[]) if e['id']==authorization_id),None)
        if prior:
            if any(prior[k]!=v for k,v in expected.items()):raise PlanningJournalError('Adoption ID reused with another authorization')
            return {'status':'already_authorized','operation_id':prior['operation_id'],'requests_sent':0,'local_operations':0}
        plugin=load_plugin(load_job(job)['category_id']);policy=compiled_image_policy(plugin)
        context=effective_design_context(policy,brand_design_brief(job));kit=_read_previous(job,plugin.category_id)[child]
        child_row=next(c for c in read_product_family(job)['family']['children'] if c['asin']==child)
        manifest=_source_manifest(_ordered_sources(_intents_by_child(job,plugin).get(child,[])),job=job)
        if scoped_design_context(kit.get('design_context'))!=scoped_design_context(context):raise ValueError('Saved proposal has stale shared design inputs; shared replanning is required')
        basis=_basis(kit['family_art_direction'],manifest,compact_product_claims(child_row,previous=kit,job=job,category_id=plugin.category_id),approved_design_references(job,child),policy['main_image_policy'],context)
        packets=[p for p in state['tool_records'] if p['role']==role and p['key']==key
            and p['response_path']==response_path and p['response_sha256']==response_sha256]
        if len(packets)!=1:raise ValueError('Select exactly one existing received proposal')
        slot=state['roles'][role]
        action,_=prepare_pending_action(job,packets[0],slot['draft'],basis,child=child,category_id=plugin.category_id,replay=True)
        journal.adopt_action(role,action,authorization_id=authorization_id,reason=reason)
        return {'status':'pending_execution','operation_id':action['operation_id'],'requests_sent':0,'local_operations':0}


def role_revision_note(job,role,origin):
    if not origin or origin.get('kind')!='tool':return None
    packet=origin['packet']
    context,_=verified_tool_decision(job,packet,role=role,key=packet['key'])
    return context.get('revision_note')


def _review_seen(job,role,origin,notes):
    return not notes or role not in notes or role_revision_note(job,role,origin)==notes[role]


def _finish_image_briefs(raw,*,source_manifest,category_id,output_inventory,job,child,trace_dir,deadline_monotonic,
        main_policy='',product_claims=(),design_references=None,checkpoint=None,
        journal=None,initial_origin=None,design_context=None,restored_roles=None,role_selection=None,preserved_briefs=None,required_counts=None,review_notes=None,prior_origins=None):
    """One role-local work scheduler; physical requests and effects are separate."""
    restored_roles=restored_roles or {}
    art=_compile_art_direction(raw['family_art_direction'],category_id=category_id,sources=source_manifest)
    initial_plan, initial_basis = initial_draft(job,initial_origin,None) if initial_origin else ({}, {})
    # Recheck the signed photograph against the current child manifest.
    from .image_reference_context import planned_edit_source
    confirmed={}
    for slot in output_inventory:
        role=slot['role']
        if slot['source_id'] or role.split('_',1)[0] not in {'func','size'} or role_selection is not None and role not in role_selection:
            continue
        matches=[b for b in initial_plan.get('image_briefs',[]) if b.get('role')==role]
        if len(matches)==1 and matches[0].get('source_id'):
            source_id=planned_edit_source(matches[0],source_manifest)
            current=next((s for s in source_manifest if s['source_id']==source_id),None)
            if current and any(s['source_id']==source_id and s['source_sha256']==current['source_sha256']
                               for s in initial_basis['sources']):
                confirmed[role]=matches[0]
    if confirmed:
        output_inventory=[{'role':s['role'],'source_id':confirmed[s['role']]['source_id']} if s['role'] in confirmed else s for s in output_inventory]
        raw={**raw,'image_briefs':[b for b in raw['image_briefs'] if isinstance(b,dict) and b.get('role') not in confirmed]+list(confirmed.values())}
    slots=task_specs({},source_manifest,inventory=output_inventory,include_optional=True)
    specs={s['role']:s['source'] for s in slots}
    missing={s['role']:s['reason'] for s in slots if not s['source']}
    selected_roles=set(specs) if role_selection is None else set(role_selection)
    if preserved_briefs is None:preserved_briefs={}
    if required_counts is not None and role_selection is None:
        if any(type(n) is not int or n<0 for n in required_counts.values()):raise VisualDesignKitError('Invalid required role counts')
        raw_drafts={row['role']:row for row in raw['image_briefs'] if isinstance(row,dict) and row.get('role') in specs}
        selected_roles=set()
        for family,count in required_counts.items():
            choices=[role for role in specs if role.split('_',1)[0]==family]
            choices.sort(key=lambda role:(role not in restored_roles,
                source_usability((specs[role] or {}).get('observation',{}))['status']!='ready',
                not isinstance(raw_drafts.get(role,{}).get('evidence_assessment'), dict)
                or raw_drafts[role]['evidence_assessment'].get('status')!='supported',role))
            selected_roles.update(choices[:count])
        preview=compile_visual_design_kit_response(raw,source_manifest=source_manifest,output_inventory=output_inventory,
            category_id=category_id,main_policy=main_policy,product_claims=product_claims,design_references=design_references)
        for row in preview['image_briefs']:
            role=row['role']
            if role in selected_roles:continue
            preserved_briefs.setdefault(role,{**{key:row.get(key,'') for key in ('role','source_id','source_sha256','source_intent_revision_id')},
                'status':'pending','draft':brief_draft(row),'failure_owner':'brief','error':'Additional frozen output deferred until the required unit closes'})
        for role in selected_roles:preserved_briefs.pop(role,None)
    deferred_restorations={role:entry for role,entry in restored_roles.items() if role in specs and role not in selected_roles}
    restored_roles={role:entry for role,entry in restored_roles.items() if role in selected_roles}
    if not selected_roles or selected_roles-set(specs):
        raise VisualDesignKitError('Planning selection contains no current output roles')
    journal=journal or PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child))
    state=journal.read();states=state['roles'];records=state['tool_records']
    drafts={b['role']:deepcopy(b) for b in raw['image_briefs'] if isinstance(b,dict) and isinstance(b.get('role'),str) and b['role'] in specs}
    for role,entry in restored_roles.items():
        if role not in specs or not entry.get('brief') or not entry.get('origin'):
            raise VisualDesignKitError('Recovered role lacks its sealed contract or origin: '+str(role))
        drafts[role]=brief_draft(entry['brief'])
    duplicates={r for r in drafts if sum(isinstance(b,dict) and b.get('role')==r for b in raw['image_briefs'])!=1}
    basis=_basis(art,source_manifest,product_claims,design_references,main_policy,design_context);catalog={s['source_id']:s for s in source_manifest}
    initial_roles = {row['role']: row for row in initial_plan.get('image_briefs', [])
                     if isinstance(row, dict) and isinstance(row.get('role'), str) and row['role'] in specs}
    tool_answered = {role for request in state['requests'].values()
                     if request['kind'] == 'tool_calls' and request['status'] == 'received'
                     for role in request.get('context', {}).get('roles', [])}
    epoch=initial_basis.get('design_context',design_context or {})
    def policy_current(role,origin=None):
        origin=origin or states[role].get('origin') or initial_origin
        try:
            return bool(origin and _review_seen(job,role,origin,review_notes) and scoped_design_context(origin_design_context(job,origin,role),[role])==scoped_design_context(design_context,[role]))
        except (OSError,ValueError,KeyError,TypeError):
            return False
    def save():journal.save_roles(states,records)
    def key(draft):return plan_key(draft,art,source_manifest,product_claims,design_references,main_policy=main_policy)
    verified_deferred=set()
    for role,saved in preserved_briefs.items():
        if role not in specs or role in selected_roles or saved['status']!='ready' or role in deferred_restorations:continue
        origin=(prior_origins or {}).get(role) or states.get(role,{}).get('origin')
        if not origin or origin.get('content_id')!=key(saved) or not policy_current(role,origin):continue
        try:verify_role_origin(job,saved,origin,child=child,for_replanning=True)
        except (OSError,ValueError,KeyError,TypeError,StopIteration):continue
        verified_deferred.add(role)
        drafts[role]=brief_draft(saved)
    def work_key(role):
        from .measurement_sources import MEASUREMENT_PRECEDENCE
        note=(review_notes or {}).get(role)
        review={'revision_note':note} if note else {}
        attachments=[(s,catalog[s]['source_sha256']) for s in review_source_ids(note) if s in catalog]
        if attachments:review['review_attachments']=attachments
        return input_revision_id({'repair':repair_key(drafts[role],art,source_manifest,product_claims,design_references,main_policy),
            'design_context':work_design_context(design_context,epoch,role),
            'contract':brief_schema(role,source_manifest,initial_basis.get('art',art),product_claims,design_references,bound=True,anchor=specs[role]['source_id'] if specs[role] else ''),
            **({'source_measurement_rule': MEASUREMENT_PRECEDENCE} if role.split('_',1)[0]=='size' else {}),
            **review})

    def set_issue(role,phase,kind,code,message,issues=None):
        states[role].update(phase=phase,blocked_work=work_key(role),issue={'kind':kind,'code':code,'message':str(message),'details':issues or []})
        states[role].pop('pause',None);save()
    def pause(role,kind,code,message):
        states[role]['pause']={'kind':kind,'code':code,'message':message};save()
    def errors(role,proposal=None):
        from .image_reference_context import unrepresented_scene_original
        from .visual_design_kit_compiler import issue
        source=specs[role] or {}
        current=drafts if proposal is None else {**drafts,role:proposal}
        issues=collect_brief_issues(current[role],source,art,source_manifest,category_id,product_claims=product_claims,design_references=design_references)
        if (not issues and len(output_inventory)>1 and unrepresented_scene_original(role,current.values(),source)):
            issues.append({**issue('/image_direction/product_sources',
                f"No planned edit uses {source['source_id']}. Design this scene on that original, or declare the compatible visual evidence it supplies in reference_uses."),
                'related_paths':['/image_direction/reference_uses','/image_direction/visual_goal',
                                 '/image_direction/presentation/state','/image_direction/presentation/visible_instances','/retained_object_ids']})
        return issues
    def snapshot():
        compiled=compile_visual_design_kit_response({'family_art_direction':art,'image_briefs':list(drafts.values())},source_manifest=source_manifest,
            output_inventory=output_inventory,category_id=category_id,main_policy=main_policy,product_claims=product_claims,
            design_references=design_references)
        for row in compiled['image_briefs']:
            role=row['role']
            if role in deferred_restorations or role in restored_roles:
                saved=deepcopy((deferred_restorations.get(role) or restored_roles[role])['brief'])
                saved['source_intent_revision_id']=row['source_intent_revision_id']
                row.clear();row.update(saved);continue
            slot=states[role] if role in selected_roles else {}
            if row['status']=='ready' and (slot.get('phase')=='ready' or role in verified_deferred):continue
            pending={k:row[k] for k in ('role','source_id','source_sha256','source_intent_revision_id')}
            cause=slot.get('issue',{}).get('message');waiting=slot.get('pause',{}).get('message')
            if role not in selected_roles:
                prior=preserved_briefs.get(role,{})
                if prior.get('status')=='pending' and all(prior.get(k)==row[k] for k in ('source_id','source_sha256')):
                    row.clear();row.update({**deepcopy(prior),**pending});continue
                cause='This output needs planning under its current evidence'
            pending.update(status='pending',draft=brief_draft(row),failure_owner='observation' if slot.get('issue',{}).get('kind')=='source' else 'tool',
                error='; '.join(x for x in (cause,waiting) if x) or row.get('error') or 'Current role needs completion')
            row.clear();row.update(pending)
        if checkpoint:checkpoint(compiled)
        return compiled
    def record_origin(role,origin,*,retain=False):
        if not origin or not policy_current(role,origin):raise ValueError('Planner origin does not match the current role policy')
        slot=states[role];draft=project_edit_brief(drafts[role],source_manifest,product_claims,category_id=category_id)
        content_id=key(draft)
        retain=retain and origin.get('content_id')==content_id
        origin={**deepcopy(origin),'content_id':content_id}
        verify_role_origin(job,draft,origin,child=child,for_replanning=retain,category_id=category_id)
        drafts[role]=draft
        slot.update(phase='ready',issue={},draft=deepcopy(draft),origin=origin);slot.pop('pause',None)
        save()
    def prepare(role):
        slot=states[role];draft=drafts[role];issues=errors(role)
        slot.pop('pause',None)
        slot['issues']=issues
        if any(e['kind']=='source' for e in issues):
            set_issue(role,'needs_source','source','source_unresolved','Required source evidence is incomplete',issues);return
        slot['draft']=deepcopy(draft);slot['issues']=issues;slot['prepared_work']=work_key(role)
        if issues:
            slot['phase']='needs_draft' if not draft.get('image_direction') else 'contract_repairable'
            slot['issue']={'kind':'contract','code':'draft_incomplete','message':'; '.join(e['path']+': '+e['message'] for e in issues),'details':issues}
        elif (slot.get('origin') or initial_origin) and not policy_current(role):
            slot['phase']='needs_policy_confirmation'
            slot['issue']={'kind':'policy','code':'role_policy_changed','message':'The original planner must decide this role under its current policy; shared design is read-only'}
        else:
            origin=slot.get('origin') or initial_origin
            try:record_origin(role,origin)
            except (OSError,ValueError,KeyError,TypeError,StopIteration) as exc:
                set_issue(role,'needs_policy_confirmation','policy','role_origin_changed',exc)
        save()
    def protocol(role,issue):
        slot=states[role];signature=input_revision_id([work_key(role),issue.get('code'),[e.get('path') for e in issue.get('actual',[]) if isinstance(e,dict)] if isinstance(issue.get('actual'),list) else None])
        count=slot.setdefault('protocol_failures',{}).get(signature,0)+1;slot['protocol_failures'][signature]=count
        set_issue(role,'blocked_protocol' if count>=2 else 'protocol_incomplete','protocol',issue.get('code','invalid_response'),issue.get('message','Incomplete response'),[issue])
    def execute_pending(role):
        slot=states[role];pending=slot['pending_action'];packet=pending['packet']
        expected,context=prepare_pending_action(job,packet,drafts[role],basis,child=child,category_id=category_id,replay=pending.get('replay',False))
        if any(pending.get(k)!=v for k,v in expected.items()):
            raise ValueError('Pending action projection changed')
        if not journal.authorized_action(role,pending):
            raise ValueError('Saved decision lacks its bound adoption record')
        slot.pop('pending_action',None)
        consume(context,packet)
    def consume(context,packet):
        role=context['role'];slot=states[role];verified=False
        if not packet:protocol(role,{'code':'missing_role','message':'Response omitted this role'});return
        try:
            frozen,decision=verified_tool_decision(job,packet,role=role,key=context['key'])
            if frozen!=context or key(drafts[role])!=context['content_id']:raise ValueError('Planner decision is stale')
            from .planning_feedback import receipt_basis
            if scoped_design_context(receipt_basis(job,packet).get('design_context',{}),[role])!=scoped_design_context(design_context,[role]):
                raise ValueError('Planner decision belongs to a stale role policy')
            verified=True
            if packet not in records:
                records.append(packet)
            if 'issue' in decision:protocol(role,decision['issue']);return
            action=decision['action']
            if action=='blocked':
                source_gap=decision['issue_type']=='source_missing'
                set_issue(role,'needs_source' if source_gap else 'blocked_evidence','source' if source_gap else 'semantic',decision['issue_type'],decision['reason'],[{'source_ids':decision['source_ids']}]);return
            after=effective_decision(context,decision,basis,category_id=category_id)
            issues=errors(role,after)
            if issues:
                if action=='patch_plan' and partial_patch_progress(drafts[role],after,specs[role],basis,category_id):
                    drafts[role]=after;slot['draft']=deepcopy(after);slot.pop('origin',None)
                    slot['phase']='needs_draft';save();prepare(role);return
                protocol(role,{'kind':'contract','code':'invalid_proposal','message':'; '.join(e['path']+': '+e['message'] for e in issues),'actual':issues});return
            if (action!='accept' and key(after)==key(drafts[role])
                    and project_edit_brief(after,source_manifest,product_claims,category_id=category_id) == after):
                protocol(role,{'code':'no_progress','message':'No executable content changed'});return
            drafts[role]=after
            record_origin(role,{'kind':'tool','packet':packet})
        except (OSError,TimeoutError,ProviderQueueUnavailable) as exc:
            if slot.get('pending_action'):
                slot['phase']='pending_execution';pause(role,'resource','operation_unavailable',str(exc))
            else:set_issue(role,'waiting_resource','resource','operation_unavailable',exc)
        except (ValueError,KeyError,TypeError) as exc:
            if slot.get('pending_action'):
                set_issue(role,'blocked_protocol','state_integrity','pending_action_invalid',str(exc))
            else:protocol(role,getattr(exc,'issue',None) or {'kind':'contract','code':'invalid_operation','message':str(exc)})
        finally:
            if slot['phase']!='dispatched' or slot.get('pending_action'):
                if verified and slot['phase'] in {'protocol_incomplete','blocked_protocol'} and context['work_kind']=='repair_contract' and context['content_id']==key(drafts[role]):
                    slot['retry_packet']=deepcopy(packet)
                elif slot['phase'] not in {'protocol_incomplete','blocked_protocol'}:
                    slot.pop('retry_packet',None)
                slot.pop('dispatch_context',None);slot.pop('dispatch_trace',None);save()
    for role,source in specs.items():
        if role not in selected_roles:continue
        slot=states.setdefault(role,{'phase':'needs_draft','protocol_failures':{}})
        if role in restored_roles:
            if slot.get('pending_action') or slot.get('dispatch_context'):
                restored_roles.pop(role)
            else:
                slot.update(phase='ready',draft=deepcopy(drafts[role]),origin=deepcopy(restored_roles[role]['origin']),issue={})
                for field in ('pause','dispatch_trace','retry_packet','prepared_work'):slot.pop(field,None)
                continue
        if role in confirmed and (slot.get('issue') or {}).get('code')=='missing_anchor' and not (slot.get('pending_action') or slot.get('dispatch_context')):
            slot.update(phase='needs_draft',issue={},draft=deepcopy(confirmed[role]))
        if slot.get('draft'):drafts[role]=deepcopy(slot['draft'])
        drafts.setdefault(role,{'role':role,'source_id':(source or {}).get('source_id','')})
        assessment = drafts[role].get('evidence_assessment') or {}
        cited_text_ready = False
        read = assessment.get('read_text') if isinstance(assessment,dict) else None
        if isinstance(read,dict) and role not in duplicates:
            family=role.split('_',1)[0]
            needs_read=assessment.get('status')=='unresolved' or family=='func'
            if family=='size' and assessment.get('status')=='supported' and source:
                from .measurement_sources import measurement_authority
                try:
                    annotations=measurement_authority(role,drafts[role]['image_direction'],source_manifest,product_claims,
                                                      assessment=assessment).get('source_annotations',{})
                    needs_read=bool(annotations.get('printed_weight_region'))
                except (KeyError,TypeError,ValueError):
                    needs_read=False  # The existing role validator reports the invalid proposal.
        else:
            needs_read=False
        if needs_read:
            from .final_source_intents import read_requested_source_text
            requested = read_requested_source_text(job,category_id,child,role,assessment['read_text'],deadline_monotonic,
                                                   optional=assessment.get('status')=='supported')
            if requested and assessment.get('status') == 'unresolved':
                set_issue(role,'needs_source','source','requested_source_text',requested,[assessment['read_text']])
                continue
            cited_text_ready = slot.get('issue',{}).get('code') == 'requested_source_text'
        if not source:
            set_issue(role,'needs_source','source','missing_anchor',missing[role]);continue
        if role in duplicates:
            set_issue(role,'blocked_protocol','protocol','duplicate_role','Duplicate role in planner output');continue
        anchor = source['source_id']
        draft = drafts[role]
        sealed = slot.get('origin') or initial_origin or {}
        original = initial_roles.get(role, {})
        if sealed.get('kind') == 'initial' and sealed['path'] != (initial_origin or {}).get('path'):
            try:original, _ = initial_draft(job, sealed, role)
            except (OSError,ValueError,KeyError,TypeError):original={}
        # The allocated gallery source identifies the slot. The role contract
        # decides whether the selected edit base and its evidence can serve it.
        anchor_changed = (draft.get('source_id') != anchor or
                          sealed.get('kind') == 'initial' and slot.get('phase') == 'ready'
                          and original.get('source_id') != anchor)
        # A prior unresolved answer belongs to the evidence it actually saw.
        source_changed = (slot['phase'] in {'needs_source','blocked_evidence'} and
                          slot.get('blocked_work') != work_key(role))
        if (slot['phase'] == 'blocked_evidence' and role not in tool_answered and initial_basis
                and original.get('evidence_assessment', {}).get('status') == 'unresolved'):
            source_changed = source_changed or key(draft) != plan_key(
                draft, art, initial_basis['sources'], initial_basis['claims'],
                initial_basis['design_references'], main_policy=initial_basis['main_policy'])
        if (anchor_changed or source_changed) and not (slot.get('pending_action') or slot.get('dispatch_context')):
            # A different edit base changes the entire view, including the goal and copy.
            drafts[role] = {'role': role, 'source_id': anchor}
            slot.update(phase='needs_draft', draft=deepcopy(drafts[role]), issue={})
            for field in ('origin','acceptance','retry_packet','prepared_work','blocked_work'):
                slot.pop(field,None)
        if slot.get('phase')=='ready':
            if not errors(role):
                origins=[slot.get('origin'),*(dict(kind='tool',packet=p) for p in reversed(records)
                    if p.get('role')==role and p.get('action') in {'accept','patch_plan','supply_plan'})]
                for candidate_origin in origins:
                    try:record_origin(role,candidate_origin,retain=candidate_origin is slot.get('origin'));break
                    except (OSError,ValueError,KeyError,TypeError,StopIteration):continue
                else:
                    slot['phase']='needs_draft'
                if slot['phase']=='ready':continue
            else:
                slot['phase']='needs_draft'
        if slot.get('dispatch_context') and not slot.get('dispatch_trace'):
            slot.pop('dispatch_context')
        if slot.get('dispatch_context') and not slot.get('pending_action'):
            context=slot['dispatch_context'];packet=None
            saved_request=next((r for r in journal.read()['requests'].values()
                                if r['context'].get('trace')==slot['dispatch_trace']),{})
            try:
                if not saved_request.get('recovery_issue'):
                    packet=recover_tool_decision(job,resolve_job_owned_path(job,slot['dispatch_trace']),context)
            except (OSError,ValueError,KeyError) as exc:
                set_issue(role,'waiting_resource','resource','planning_receipt_unresolved',str(exc))
                continue
            if packet:
                for identity,request in journal.read()['requests'].items():
                    if request.get('context',{}).get('trace')==slot['dispatch_trace']:
                        journal.settle(identity,result_path=packet['response_path'])
                consume(context,packet);continue
            if journal.blocking_requests({'roles':[role]}):
                # A later correction can time out after a usable earlier response was
                # saved. Recheck that response against its original role and evidence.
                for prior_packet in reversed(records):
                    if prior_packet.get('role')!=role or prior_packet.get('key')!=key(drafts[role]):continue
                    if prior_packet.get('action') not in {'patch_plan','supply_plan'}:continue
                    try:
                        previous,decision=verified_tool_decision(job,prior_packet,role=role,key=prior_packet['key'])
                        if previous.get('revision_note')!=(review_notes or {}).get(role):continue
                        after=effective_decision(previous,decision,basis,category_id=category_id)
                        if project_edit_brief(after,source_manifest,product_claims,category_id=category_id) == after:continue
                        if collect_brief_issues(after,source,art,source_manifest,category_id,product_claims=product_claims,design_references=design_references):continue
                        consume(previous,prior_packet)
                        if slot['phase']=='ready':break
                    except (OSError,ValueError,KeyError,TypeError):continue
                if slot['phase']=='ready':continue
                set_issue(role,'waiting_resource','resource','planning_receipt_unresolved','Recover this role\'s original planning receipt')
                continue
            if slot.get('issue',{}).get('code')!='planning_recovery_exhausted':
                slot.pop('dispatch_context',None);slot.pop('dispatch_trace',None)
        # Older journals can contain a retired quota wait. Resume from the actual draft.
        if slot['phase']=='budget_exhausted':
            slot['phase']='needs_draft'
        if (slot.get('pause') or {}).get('kind')=='budget':slot.pop('pause')
        if slot['phase'] in {'blocked_evidence','blocked_protocol','needs_source'}:
            changed=(cited_text_ready or slot.get('blocked_work')!=work_key(role) or slot.get('issue',{}).get('code')=='planner_unresolved')
            if not changed and slot['phase']=='blocked_protocol' and slot.get('retry_packet'):
                packet=slot['retry_packet']
                prior,_=verified_tool_decision(job,packet,role=role,key=key(drafts[role]))
                if (slot.get('issue',{}).get('code')=='invalid_proposal' and not errors(role)
                         and project_edit_brief(drafts[role],source_manifest,product_claims,category_id=category_id) != drafts[role]):
                    consume(prior,packet);continue
                coupled=writable_fields([e for e in errors(role) if e.get('related_paths')])
                changed=bool(set(coupled)-set(prior.get('writable_fields',[])))
            current=journal.read()
            recovered=(slot.get('issue',{}).get('code')=='planning_recovery_exhausted'
                and not journal.pending_request_ids(current,[role])
                and not journal.authorization_issues(current,[role]))
            if not changed and not recovered:continue
            slot['phase']='needs_draft'
        if slot['phase']=='dispatched' and not slot.get('pending_action'):
            slot['phase']='needs_draft'
        if slot.get('pending_action'):
            try:execute_pending(role)
            except (OSError,TimeoutError,ProviderQueueUnavailable) as exc:
                slot['phase']='pending_execution';pause(role,'resource','pending_operation',str(exc))
            except (ValueError,KeyError,TypeError) as exc:
                set_issue(role,'blocked_protocol','state_integrity','pending_action_invalid',str(exc))
            continue
        if slot.get('prepared_work')!=work_key(role) or slot['phase'] in {'needs_draft','waiting_resource'}:prepare(role)
    # Recover a purchased decision only under its original evidence and execution scope.
    for role,slot in states.items():
        if role not in selected_roles:continue
        issue=slot.get('issue') or {}
        if issue.get('code')!='invalid_operation':continue
        current=key(drafts[role])
        packet=next((p for p in reversed(records) if p.get('role')==role and p.get('key')==current),None)
        if not packet:continue
        try:
            context,decision=verified_tool_decision(job,packet,role=role,key=current)
            if context.get('content_id')!=current or context.get('revision_note')!=(review_notes or {}).get(role):continue
            if decision.get('action') not in {'accept','patch_plan','supply_plan'}:continue
            consume(context,packet)
        except (OSError,ValueError,KeyError,TypeError):
            continue
    snapshot()
    wire_image_sizes={}
    def role_context(role):
        slot=states[role];draft=drafts[role];issues=errors(role)
        permitted_art = scoped_planning_art(art, (design_context or {}).get('policy'), [role])
        kind=('create_draft' if not draft.get('image_direction') or draft.get('_wire_error') else
              'repair_contract' if issues else 'confirm_policy')
        fields=[] if kind=='create_draft' else writable_fields(issues,semantic=not issues)
        context={'role':role,'key':key(draft),'content_id':key(draft),'draft':deepcopy(draft),'work_kind':kind,'source_ids':list(catalog),
            'design_context_id':input_revision_id(scoped_design_context(design_context,[role])),
            'issues':issues,'writable_fields':fields,
            'field_specs':{k:v for k,v in field_specs(role,source_manifest,permitted_art,product_claims,design_references).items() if k in fields},
            'brief_schema':brief_schema(role,source_manifest,permitted_art,product_claims,design_references,anchor=draft.get('source_id','')) if kind=='create_draft' else None,
            'removable_fields':{f'drop_{i}':path for i,path in enumerate(path for e in issues for path in e.get('removable_paths',[]))}}
        if review_notes and role in review_notes:context['revision_note']=review_notes[role]
        retry=slot.get('retry_packet')
        if retry and slot['phase'] in {'protocol_incomplete','contract_repairable'} and slot.get('blocked_work')==work_key(role) and retry['key']==key(draft):
            # Retry the rejected transaction, including its original issue and write set.
            # Recomputing only machine errors loses externally supplied repair intent.
            prior,_=verified_tool_decision(job,retry,role=role,key=key(draft))
            coupled=[e for e in issues if e.get('related_paths')]
            context=deepcopy(prior)
            if coupled:
                paths={e['path'] for e in coupled}
                context['issues']=[e for e in context['issues'] if e['path'] not in paths]+coupled
                context['writable_fields']=sorted(set(context['writable_fields'])|set(writable_fields(coupled)))
                context['field_specs']={k:v for k,v in field_specs(role,source_manifest,permitted_art,product_claims,design_references).items() if k in context['writable_fields']}
        if slot.get('issue',{}).get('kind')=='protocol' and slot.get('blocked_work')==work_key(role):
            context['last_operation_error']=deepcopy(slot['issue'])
        context['response_schema']=response_row_schema(context)
        return context

    def send(request):
        contexts=request['contexts']
        group=[c['role'] for c in contexts]
        dispatch=trace_dir/('work-'+uuid.uuid4().hex)
        owned={r:{**deepcopy(states[r]),'phase':'dispatched','dispatch_context':c} for r,c in zip(group,contexts)}
        def invoke(identity,dispatch,provider):
            def observe(event):
                if event.get('event')=='request_count':journal.physical(identity,event['physical_request_count'])
            return request_planner_tool_decisions(request,job=job,trace_dir=dispatch,deadline_monotonic=deadline_monotonic,
                preferred_client_name=provider,attempt_observer=observe)
        try:
            request_context={'roles':group,'work_keys':[c['key'] for c in contexts]}
            if len(group)==1 and specs[group[0]]:request_context['edit_source_sha256']=specs[group[0]]['source_sha256']
            identity,dispatch,packets=journal.execute_request('tool_calls',job=job,trace=dispatch,
                context=request_context,invoke=invoke,roles=owned)
            journal.settle(identity,result_path=(dispatch/'response.json').relative_to(job).as_posix())
            return owned,packets,None
        except Exception as exc:
            return owned,{},exc

    while time.monotonic()<deadline_monotonic:
        work=[r for r in specs if r in selected_roles and not states[r].get('pending_action') and states[r]['phase'] in {'needs_draft','contract_repairable','protocol_incomplete','needs_policy_confirmation'}]
        current=journal.read()
        for role in list(work):
            if journal.pending_request_ids(current,[role]):
                set_issue(role,'waiting_resource','resource','planning_receipt_unresolved','Recover this role\'s original planning receipt before another POST')
                work.remove(role);continue
            if journal.authorization_issues(current,[role]):
                set_issue(role,'blocked_protocol','resource','planning_recovery_exhausted','Check this role\'s retained planning disposition before another POST')
                work.remove(role);continue
            last=states[role].get('output_limit',{})
            if last.get('roles')==1 and last.get('content_id')==key(drafts[role]):
                states[role]['phase']='waiting_resource'
                pause(role,'resource','output_limit','Single-role output was truncated; unchanged request retained, no automatic repeat')
                work.remove(role)
        if not work:break
        # New work has one receipt per slot. An explicitly authorized replacement of a
        # historical multi-slot POST keeps its original one-POST scope.
        grants=[set(journal.replacement_roles(r)) for k,r in current['requests'].items()
                if r['kind']=='tool_calls' and journal._authorization_current(current,k)]
        requests=[]
        remaining=list(work)
        while remaining:
            first=remaining[0]
            group=next((g for g in grants if first in g),{first})
            batch=[role for role in remaining if role in group]
            remaining=[role for role in remaining if role not in group]
            contexts=[role_context(role) for role in batch]
            request=prepare_tool_request(contexts,job=job,child=child,source_manifest=source_manifest,
                product_claims=product_claims,shared_design=art,design_references=design_references,
                main_policy=main_policy,design_context=design_context,image_sizes=wire_image_sizes,
                neighboring_views={r:(b.get('image_direction') or {}).get('visual_goal','') for r,b in drafts.items()
                    if r not in batch and states.get(r,{}).get('phase')=='ready'})
            if request['minimum_wire_bytes']>vision_gemini_client.MAX_VISION_REQUEST_BYTES:
                for role in batch:set_issue(role,'waiting_resource','resource','request_too_large','Role evidence exceeds the request byte budget')
                continue
            for role,context in zip(batch,contexts):
                states[role].pop('retry_packet',None)
                states[role].pop('pause',None)
                states[role].update(phase='dispatched',dispatch_context=context)
            requests.append(request)
        if not requests:break
        save()
        with ThreadPoolExecutor(max_workers=min(4,len(requests))) as pool:
            futures={pool.submit(copy_context().run,send,request):request['contexts'] for request in requests}
            for future in as_completed(futures):
                contexts=futures[future]
                owned,packets,exc=future.result()
                for context in contexts:
                    role=context['role'];slot=states[role]
                    if owned[role].get('dispatch_trace'):slot['dispatch_trace']=owned[role]['dispatch_trace']
                    else:slot.pop('dispatch_context',None)
                    if exc is None:
                        slot.pop('output_limit',None);consume(context,packets.get(role))
                    else:
                        from .status import exception_recovery
                        disposition,recovery=exception_recovery(exc,'brief');code=recovery['reason_code']
                        if getattr(exc,'status','')=='output_limit' or 'output_limit' in str(exc):
                            slot['output_limit']={'content_id':key(drafts[role]),'roles':len(contexts)}
                        closed=code=='planning_recovery_exhausted'
                        set_issue(role,'blocked_protocol' if closed else 'waiting_resource','resource',
                            code if closed or disposition=='retryable' or code=='planning_receipt_unresolved' else 'planner_unavailable',exc)
                snapshot()
    for role,slot in states.items():
        if role in selected_roles and not (slot.get('pending_action') or slot.get('pause')) and slot['phase'] in {'needs_draft','contract_repairable','protocol_incomplete','needs_policy_confirmation'}:
            pause(role,'resource','invocation_deadline','Invocation deadline reached')
    return snapshot()


def _kit_identity(art_id,main_policy,sources,claims,refs,snapshot,design_context=None):
    return input_revision_id({'design_context':design_context or {},'family_design_id':art_id,'main_image_policy':main_policy,'source_references':sources,'product_claims':claims,
        'approved_design_references':refs,'image_briefs':snapshot['image_briefs'],'output_inventory':snapshot['output_inventory']})


def planning_revision_inputs_current(job,kit,original_id):
    if kit['visual_design_kit_id']==original_id:return True
    for snapshot in saved_plan_snapshots(journal_path(job,kit['child']).parent):
        if _kit_identity(kit['family_design_id'],kit['main_image_policy'],kit['source_references'],kit['product_claims'],
                kit['approved_design_references'],snapshot,kit['design_context'])==original_id:return True
    return False


def validate_visual_design_kit(data,*,source_manifest,product_claims=(),category_id='',main_policy='',design_references=None):
    validate_compiled_visual_design_kit(data,source_manifest=source_manifest,product_claims=product_claims,category_id=category_id,main_policy=main_policy,design_references=design_references)


def validate_visual_design_kit_row(row,category_id='',*,for_replanning=False,job_dir=None):
    if not isinstance(row,dict) or set(row)!=_ROW_FIELDS or row.get('schema_version')!=VISUAL_DESIGN_KIT_SCHEMA_VERSION or row.get('policy_version')!=VISUAL_DESIGN_KIT_POLICY_VERSION:
        raise VisualDesignKitError('Current visual-plan storage required; no implicit conversion')
    if category_id and row['category_id']!=category_id:raise VisualDesignKitError('Plan category mismatch')
    _validate_source_manifest(row['source_references'])
    if not isinstance(row['design_context'],dict) or set(row['design_context'])!={'brand_brief','policy'}:
        raise VisualDesignKitError('Visual plan has no bound design input context')
    art_id=row['family_design_id']
    snapshot={k:row[k] for k in ('family_art_direction','image_briefs','output_inventory')}
    if set(row['planner'])!=_PLANNER_FIELDS or row['planner']['response_fingerprint']!=input_revision_id(snapshot):raise VisualDesignKitError('Planner provenance changed')
    if row['visual_design_kit_id']!=_kit_identity(art_id,row['main_image_policy'],row['source_references'],row['product_claims'],row['approved_design_references'],snapshot,row['design_context']):
        raise VisualDesignKitError('Visual plan identity changed')
    if (not isinstance(row['child'],str) or not row['child'] or not isinstance(row['image_briefs'],list)
            or sorted(b['role'] for b in row['image_briefs'])!=sorted(i['role'] for i in row['output_inventory'])):
        raise VisualDesignKitError('Stored child/role inventory changed')
    if for_replanning:task_specs({},row['source_references'],inventory=row['output_inventory'],include_optional=True)
    else:
        recovered=_recovered_ready_roles(job=job_dir,row=row,category_id=row['category_id'])
        projected=deepcopy(snapshot)
        if recovered:
            current_sources={s['role']:s['source'] or {} for s in task_specs({},row['source_references'],
                inventory=row['output_inventory'],include_optional=True)}
            by_role={b['role']:b for b in projected['image_briefs']}
            for role in recovered:
                source=current_sources.get(role,{})
                by_role[role]={'role':role,'source_id':source.get('source_id',''),
                    'source_sha256':source.get('source_sha256',''),
                    'source_intent_revision_id':source.get('input_revision_id',''),'status':'pending',
                    'error':'Saved accepted role is validated against its sealed source basis','draft':{},'failure_owner':'tool'}
            projected['image_briefs']=[by_role[b['role']] for b in projected['image_briefs']]
        validate_visual_design_kit(projected,source_manifest=row['source_references'],product_claims=row['product_claims'],category_id=row['category_id'],
            main_policy=row['main_image_policy'],design_references=row['approved_design_references'])
    if row['source_coverage']!=_coverage(row['source_references'],row['output_inventory']):raise VisualDesignKitError('Source coverage projection changed')


def _planner_trace_current(job,row):
    try:
        planner=row['planner'];prompt=resolve_job_owned_path(job,planner['prompt_path']);response=resolve_job_owned_path(job,planner['response_path'])
        if file_sha256(prompt)!=planner['request_fingerprint'] or input_revision_id(read_json(response))!=planner['response_fingerprint']:return False
        if input_revision_id({k:row[k] for k in ('family_art_direction','image_briefs','output_inventory')})!=planner['response_fingerprint']:return False
        origin=planner['initial_origin']
        origin_path=resolve_job_owned_path(job,origin['path'])
        if not origin_path.is_relative_to(journal_path(Path(job).resolve(),row['child']).parent):return False
        _,initial_basis=initial_draft(job,origin,None)
        seal=read_json(origin_path)
        sealed=seal['inventory'];current=row['output_inventory']
        inventory_valid=output_inventory_extends(sealed,current,row['source_references'])
        if not inventory_valid:
            prior={s['role']:s for s in sealed}
            for snapshot in saved_plan_snapshots(journal_path(job,row['child']).parent):
                for slot in snapshot['output_inventory']:prior.setdefault(slot['role'],slot)
            assigned = {slot['role']:slot['source_id'] for slot in current}
            changed = [s for role,s in prior.items() if assigned.get(role) != s['source_id']]
            replaced = _superseded_gallery_roles(job,row,changed,row['source_references'],statement_anchors(row['product_claims']))
            inventory_valid = output_inventory_extends(sealed,current,row['source_references'],
                superseded=replaced-assigned.keys(), rebound=replaced & assigned.keys())
        if (not inventory_valid
                or scoped_planning_art(initial_basis['art'], row['design_context']['policy'],
                    ('main','scene','func','size')) != row['family_art_direction']
                or scoped_design_context(initial_basis.get('design_context'))!=scoped_design_context(row['design_context'])):return False
        return True
    except Exception:return False


def _role_basis_matches_current(job,row,brief,basis,*,sources=None,claims=None,refs=None,policy=None,child_row=None,candidate_ref=None):
    """A sealed accepted role may survive a source-ID revision only when its inputs remain exact."""
    sources=sources if sources is not None else row['source_references']
    claims=claims if claims is not None else row['product_claims']
    refs=refs if refs is not None else row['approved_design_references']
    from .plugin import load_plugin
    policy=policy or compiled_image_policy(load_plugin(row['category_id']))
    role_scope=[brief['role']]
    if _misclassified_gallery_roles([brief], sources, statement_anchors(claims)):return False
    chosen={r['reference_id'] for r in brief['image_direction'].get('design_transfer',[])}
    if (scoped_design_context(row['design_context'],role_scope)!=scoped_design_context(effective_design_context(policy,brand_design_brief(job)),role_scope)
            or role_art_direction(basis['art'], brief['image_direction'], brief['role'], main_policy=row['main_image_policy'])
            != role_art_direction(row['family_art_direction'], brief['image_direction'], brief['role'], main_policy=row['main_image_policy'])
            or scoped_design_context(basis.get('design_context'),role_scope)!=scoped_design_context(row['design_context'],role_scope)
            or basis.get('main_policy')!=policy.get('main_image_policy')
            or [design_reference_semantics(r) for r in basis.get('design_references',[]) if r['source_id'] in chosen]!=
               [design_reference_semantics(r) for r in refs if r['source_id'] in chosen]):return False
    from .visual_semantics import recovery_facts_match
    from .planning_identity import _copy_ids
    statement_ids={k for k in brief.get('image_direction',{}).get('measurement_ids',[]) if k.startswith('statement:')}
    old_statements=statement_catalog(basis.get('claims',[]),brief['role']);new_statements=statement_catalog(claims,brief['role'])
    if any(k not in new_statements or old_statements.get(k)!=new_statements[k] for k in statement_ids):return False
    old_claims={r['field_path']:r['text'] for r in basis.get('claims',[]) if isinstance(r,dict) and r.get('field_path')}
    current_claims={r['field_path']:r['text'] for r in claims if isinstance(r,dict) and r.get('field_path')}
    used=consumed_source_ids(brief,basis['sources'])
    referenced={r['field_path'] for r in basis.get('claims',[]) if r.get('evidence_id') in _copy_ids(brief)}
    referenced.update(e['fact_id'] for s in basis['sources'] if s['source_id'] in used
        for obj in s['observation'].get('objects',[]) for e in obj.get('membership_evidence',[]) if e['fact_id']!='gallery.child')
    # Compare a structured field with the same verified child attribute even when
    # the extractor has not projected it into specs. A changed value must differ.
    components='product.specs.included_components'
    raw_parts={value for path,value in current_claims.items() if path.startswith('product.raw.')
               and path.rsplit('.',1)[-1].casefold() in _INCLUDED_FIELDS}
    if components in old_claims and components not in current_claims and len(raw_parts)==1:
        current_claims[components]='included components: '+next(iter(raw_parts))
    # Same-original supplementary statements supply new planning options. Only a
    # statement consumed by this saved role can alter its accepted evidence.
    for path in current_claims.keys() - old_claims.keys():
        if path.startswith('product.raw.') and path not in referenced:
            current_claims.pop(path)
    # Local role reuse checks the numeric facts this purchased output conveys.
    # A newly read overall dimension is irrelevant to a non-dimensional photo.
    from .text_evidence import extract_measurements,measurement_qualifiers
    from .visual_design_kit_compiler import brief_draft
    draft=brief_draft(brief)
    if not draft.get('image_direction',{}).get('measurement_ids') and not extract_measurements(
            json.dumps([draft.get('display_copy'),draft.get('image_direction')],ensure_ascii=False)):
        optional={'length','height','width','depth','item_depth','dimensions','physical_dimensions','clearance','inner_length','inner_width'}
        for path in set(old_claims)|set(current_claims):
            if path.rsplit('.',1)[-1] in optional and path not in referenced:
                old_claims.pop(path,None);current_claims.pop(path,None)
    if not recovery_facts_match(old_claims,current_claims,category_id=row['category_id'],referenced_fields=referenced):return False
    old_by_id={s['source_id']:s for s in basis.get('sources',[])}
    current_by_id={s['source_id']:s for s in sources}
    if not used:return False
    candidate_dir=Path(job)/'reports/candidate_manifests'/row['child']/brief['role']
    needs_candidate=candidate_ref is not None or any(candidate_dir.glob('*/candidate*.json'))
    if not needs_candidate and brief['role'].split('_',1)[0]=='func' and (
            project_edit_brief(draft,sources,claims,category_id=row['category_id'])!=
            project_edit_brief(draft,basis['sources'],basis['claims'],category_id=row['category_id'])):
        return False
    # A paid correction may precede its replacement image. An earlier picture cannot
    # be evidence for that new plan. Validate the actual source obligations instead.
    if (needs_candidate and candidate_ref is None and role_revision_note(job,brief['role'],row['planner']['role_origins'].get(brief['role']))
            and project_edit_brief(draft,sources,claims,category_id=row['category_id'])==
                project_edit_brief(draft,basis['sources'],basis['claims'],category_id=row['category_id'])):
        needs_candidate=False
    enriched_diagram=False
    for source_id in used:
        old=old_by_id.get(source_id);current=current_by_id.get(source_id)
        if (not old or not current or old['source_path']!=current['source_path']
                or source_usability(current['observation'])['status']!='ready'):
            return False
        previous = source_dependency(old,brief=draft,sources=basis['sources'])
        now = source_dependency(current,brief=draft,sources=sources)
        sealed_labels=(needs_candidate and old.get('input_revision_id') and old['input_revision_id']==current.get('input_revision_id')
                       and old.get('role')==current.get('role') and old['source_sha256']==current['source_sha256'])
        if sealed_labels:
            recorded_types={c['evidence_id']:c['type'] for c in previous['claims']}
            for c in now['claims']:
                recorded=recorded_types.get(c['evidence_id'])
                if recorded in {'source_visible','demonstration_label'} and c['type'] in {'source_visible','demonstration_label'}:
                    c['type']=recorded
        if (('demonstration' in old['observation'].get('reference_purposes', [])) != ('demonstration' in current['observation'].get('reference_purposes', []))
                and not (sealed_labels and any(c.get('type')=='demonstration_label' for s in (old,current) for c in s.get('claims',[])))):
            return False
        needs_candidate |= previous != now
        for record in (previous, now):
            obs = record['observation']
            if obs.get('evidence_origin')=='local_gallery' and len(obs.get('objects') or [])==1 and obs['objects'][0].get('object_id')=='product':
                obj = obs['objects'][0]
                # Gallery registration changed independently of the original pixels.
                if current['observation'].get('product_extent')=='unassessed':
                    obs['product_extent']='unassessed'
                    obs.pop('reference_purposes',None)
                    obs['objects']=[{k:v for k,v in obj.items() if k!='membership_evidence'}]
        if previous['measurements']!=now['measurements']:
            direction=draft.get('image_direction',{})
            # An issued full-diagram edit carries the printed marks on the original pixels.
            # A crop, a lost quantity or a numbered caption still needs its exact binding.
            if (not needs_candidate or brief['role'].split('_',1)[0]!='size'
                    or source_id!=brief['source_id'] or direction.get('product_sources',[])[:1]!=[source_id]
                    or direction.get('presentation',{}).get('measurement_panel')!=[0,0,1000,1000]):
                return False
            copy=draft.get('display_copy') or {}
            for caption in [copy.get('title'),*copy.get('labels',[])]:
                if caption and any(k.startswith('measurement:'+source_id+':') for k in caption['evidence_ids']):
                    if caption.get('target') or extract_measurements(caption['text']) or caption is not copy.get('title'):return False
            from collections import Counter
            def marks_by_part(marks):
                return Counter((m['measurement_kind'],m['canonical_pair'],m.get('source_label',''),
                                tuple(v['canonical_pair'] for v in extract_measurements(m['text'])) or (m['text'],),
                                measurement_qualifiers(m['text'])) for m in marks)
            if marks_by_part(previous['measurements'])-marks_by_part(current.get('measurements',[])):return False
            previous['measurements']=now['measurements']
            if old['observation'].get('reference_purposes')==current['observation'].get('reference_purposes'):
                for item in (previous,now):item['observation'].pop('reference_purposes',None)
            enriched_diagram=True
        if previous!=now:return False
        for source in (old,current):
            try:path=resolve_job_owned_path(Path(job),source['source_path'])
            except ValueError:return False
            if not path.is_file() or file_sha256(path)!=source['source_sha256']:return False
    if not needs_candidate:
        return not collect_brief_issues(draft,current_by_id[brief['source_id']],row['family_art_direction'],
                                        sources,row['category_id'],product_claims=claims,design_references=refs)
    from .image_tasks import _form_task
    from .candidate_state import saved_candidate_matches_task
    child_row=child_row or next(c for c in read_product_family(job)['family']['children'] if c['asin']==row['child'])
    plugin=load_plugin(row['category_id'])
    spec=next(s for s in task_specs(child_row,basis['sources'],inventory=row['output_inventory'],include_optional=True) if s['role']==brief['role'])
    executable={**row,'source_references':basis['sources'],'product_claims':basis['claims'],
        'family_art_direction':basis['art'],'family_design_id':row['family_design_id'],
        'approved_design_references':basis['design_references'],'image_briefs':[brief]}
    task=_form_task(job=Path(job),plugin=plugin,child=child_row,spec=spec,design_kit=executable,
        image_policy=compiled_image_policy(plugin),product_type=plugin.product_type)
    if enriched_diagram:
        from .image_tasks import _recorded_task_prompt
        from .measurement_sources import SOURCE_ANNOTATION_RULE
        if task['formation_status']!='ready' or SOURCE_ANNOTATION_RULE not in (_recorded_task_prompt(Path(job),task,issued=True) or ''):return False
    return task['formation_status']=='ready' and saved_candidate_matches_task(Path(job),task,candidate_ref=candidate_ref)


def _recovered_ready_role(job,row,brief,*,origin=None,sources=None,claims=None,refs=None,policy=None,child_row=None):
    """Verify the sealed role against the current inputs used by that individual edit."""
    if brief.get('status')!='ready':return None
    origin=origin or (row.get('planner') or {}).get('role_origins',{}).get(brief['role'])
    if not isinstance(origin,dict):return None
    try:
        basis=verify_role_origin(Path(job),brief,origin,child=row['child'],for_replanning=True,planner=row.get('planner'))
        if _role_basis_matches_current(job,row,brief,basis,sources=sources,claims=claims,refs=refs,policy=policy,child_row=child_row):
            return basis
    except Exception:return None
    return None


def _recovered_ready_roles(job,row,category_id=''):
    recovered={}
    if job is None:return recovered
    child_row=None
    for brief in row['image_briefs']:
        origin=row['planner']['role_origins'].get(brief['role'],{})
        if brief.get('status')!='ready' or plan_key(brief,row['family_art_direction'],row['source_references'],
                row['product_claims'],row['approved_design_references'],main_policy=row['main_image_policy'])==origin.get('content_id'):continue
        child_row=child_row or next(c for c in read_product_family(job)['family']['children'] if c['asin']==row['child'])
        basis=_recovered_ready_role(job,row,brief,child_row=child_row)
        if basis:recovered[brief['role']]=basis
    return recovered


def read_visual_design_kits(job_dir,*,plugin=None):
    job=Path(job_dir).resolve();path=job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT
    if not path.is_file():raise VisualDesignKitError('Current visual plan is missing: '+str(path))
    children={};seen=set();stale=[]
    for row in read_jsonl(path):
        validate_visual_design_kit_row(row,plugin.category_id if plugin else '',for_replanning=True,job_dir=job)
        if row['child'] in seen:raise VisualDesignKitError('Duplicate child visual plan: '+row['child'])
        seen.add(row['child'])
        if not _planner_trace_current(job,row):
            stale.append(row['child'])
            continue
        # Preserve the signed plan. ImageTask formation owns role-local currentness
        # and its blocked projection; changing this envelope invalidates its seal.
        children[row['child']]=row
    return {'schema_version':VISUAL_DESIGN_KIT_SCHEMA_VERSION,'children':children,'tasks':list(children.values()),
        'stale_children':stale}


def _read_previous(job,category_id,*,rows=None):
    if not (job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT).is_file():return {}
    previous={};seen=set()
    for row in read_jsonl(job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT) if rows is None else rows:
        validate_visual_design_kit_row(row,category_id,for_replanning=True,job_dir=job)
        if row['child'] in seen:raise VisualDesignKitError('Duplicate child visual plan: '+row['child'])
        seen.add(row['child'])
        if _planner_trace_current(job,row):previous[row['child']]=row
    return previous


def current_visual_role_bases(job,plugin,child,row,*,child_row=None,sources=None,policy=None,roles=None):
    """One dependency projection: current roles map to None, saved-output roles to their verified basis."""
    child_row=child_row or next(c for c in read_product_family(job)['family']['children'] if c['asin']==child)
    manifest=_source_manifest(_ordered_sources(sources if sources is not None else _intents_by_child(job,plugin).get(child,[])),job=job)
    claims=compact_product_claims(child_row,previous=row,job=job,category_id=plugin.category_id);refs=approved_design_references(job,child);policy=policy or compiled_image_policy(plugin)
    context=effective_design_context(policy,brand_design_brief(job))
    if policy['main_image_policy']!=row['main_image_policy'] or scoped_design_context(row.get('design_context'))!=scoped_design_context(context):return {}
    obsolete = _misclassified_gallery_roles(row['output_inventory'],manifest,statement_anchors(claims),briefs=row['image_briefs'])
    current={}
    for brief in row['image_briefs']:
        if roles is not None and brief['role'] not in roles:continue
        if brief.get('status')!='ready' or brief['role'] in obsolete:continue
        origin=row['planner']['role_origins'].get(brief['role'])
        if not isinstance(origin,dict):continue
        try:basis=verify_role_origin(job,brief,origin,child=child,for_replanning=True,planner=row.get('planner'))
        except Exception:continue
        scope=[brief['role']]
        if (scoped_design_context(row['design_context'],scope)!=scoped_design_context(context,scope)
                or scoped_design_context(basis.get('design_context'),scope)!=scoped_design_context(context,scope)):continue
        if plan_key(brief,row['family_art_direction'],manifest,claims,refs,main_policy=row['main_image_policy'])==origin.get('content_id'):
            current[brief['role']]=basis if 'execution_brief' in basis else None;continue
        basis=_recovered_ready_role(job,row,brief,sources=manifest,claims=claims,refs=refs,policy=policy,child_row=child_row)
        if basis:current[brief['role']]=basis
    return current


def visual_design_kit_row_current(job_dir,plugin,child,row,*,child_row=None,sources=None,policy=None):
    try:
        job=Path(job_dir).resolve();validate_visual_design_kit_row(row,plugin.category_id,job_dir=job)
        if row['child']!=child or not _planner_trace_current(job,row):return False
        current=current_visual_role_bases(job,plugin,child,row,child_row=child_row,sources=sources,policy=policy)
        return all(b['role'] in current for b in row['image_briefs'] if b['status']=='ready')
    except Exception:return False


def visual_design_kits_current(job_dir,plugin,*,config_path=''):
    try:
        rows=read_visual_design_kits(job_dir,plugin=plugin)['children']
        scope=read_run_scope(job_dir)
        if set(rows)!=set(scope['selected_children']):return False
        children={c['asin']:c for c in read_product_family(job_dir)['family']['children']}
        sources=_intents_by_child(job_dir,plugin);policy=compiled_image_policy(plugin)
        requested_roles=requested_image_slots(scope,required_role_policy(plugin).counts)
        return all(visual_design_kit_row_current(job_dir,plugin,k,r,child_row=children[k],sources=sources.get(k,[]),policy=policy)
            and all(b['status']=='ready' for b in r['image_briefs'])
            and _gallery_inventory_current(job_dir,r,sources.get(k,[]),requested_roles,required_role_policy(plugin).counts) for k,r in rows.items())
    except Exception:return False


def _gallery_inventory_current(job,row,sources,roles,counts):
    return initial_output_inventory(sources,previous=row,statement_sources=statement_anchors(row['product_claims']),
                                    requested_roles=roles,requested_counts=counts,job=job)==row['output_inventory']


def production_gallery_current(job,plugin,child):
    roles=requested_image_slots(read_run_scope(job),required_role_policy(plugin).counts)
    row=read_visual_design_kits(job,plugin=plugin)['children'].get(child)
    sources=_intents_by_child(job,plugin,children={child}).get(child,[])
    return bool(row and _gallery_inventory_current(job,row,sources,roles,required_role_policy(plugin).counts))


def resolve_visual_design_kit(artifact,child):
    row=artifact.get('children',{}).get(str(child));validate_visual_design_kit_row(row);return row


def compact_product_facts(child):
    normalized=child.get('normalized_facts') or {};facts=effective_product_facts(child)
    return {'title':source_fact_records(child).get('product.title',''),'variation':visual_variation_values(child),'color':visual_product_color(child),
        'size':facts.get('size') or '','style':facts.get('style') or '','package':normalized.get('package') or child.get('package') or '',
        'fact_resolutions':fact_resolutions(child),'material_and_context_specs':{k:v for k,v in facts.items() if any(t in str(k).lower() for t in ('material','finish','color','style','room','mount'))},
        'market_context':{'site':'US','language':'English','price_position':'unconfirmed'}}


def compact_product_claims(child,*,previous=None,job=None,category_id=''):
    rows=[];seen=set()
    facts=source_fact_records(child)
    if job is not None and (Path(job)/'source'/'apify_raw').is_dir():
        from products.generic_extractors import detail_rows
        from .source_fetch.apify_client import returned_asin
        from .product_family import read_product_family
        source=read_product_family(job,source_snapshot=True)['source']
        child_id=child['asin'];digest=source.get('raw_sha256',{}).get(child_id)
        if digest and source.get('raw_dir'):
            path=resolve_job_owned_path(job,Path(source['raw_dir'])/(child_id+'.json'))
            if path.is_file() and file_sha256(path)==digest:
                raw=read_json(path)
                if returned_asin(raw)==child_id:
                    for group,label,value in detail_rows(raw):
                        if label.casefold() in _INCLUDED_FIELDS:
                            facts[f'product.raw.{group}.{label}']=value
    for origin,text in facts.items():
        if has_bad_encoding(text) or (origin,text.casefold()) in seen:continue
        seen.add((origin,text.casefold()));rows.append({'evidence_id':input_revision_id({'origin':origin,'text':text})[:20],'field_path':origin,
            'text':us_measurement_text(f"{origin.split('.')[-1].replace('_',' ')}: {text}" if origin.startswith(('product.specs.','product.product_specific.')) else text),
            'type':'fact_resolution' if origin.startswith('product.fact_resolutions.') else 'source_product_statement'})
    if previous:
        from .visual_semantics import same_fact_meaning
        old=previous['product_claims']
        if same_fact_meaning({r['field_path']:r['text'] for r in old},{r['field_path']:r['text'] for r in rows}):
            # Reuse the verified immutable statement IDs, not a newly fabricated
            # approval. Real value/status changes still return the current facts.
            rows=claim_scope(old)
    if job is not None and category_id:
        from .measurement_sources import current_statement_bindings
        for statement in current_statement_bindings(job,child,category_id):
            target=next((r for r in rows if r['field_path']==statement['field_path']),None)
            if target is not None:target.setdefault('measurement_statements',[]).append(statement)
    return rows


def _intents_by_child(job,plugin,*,children=None):
    groups={}
    for row in selected_task_source_intents(job,plugin=plugin,children=children,include_excluded=True):groups.setdefault(row['child'],[]).append(row)
    return groups


def _ordered_sources(rows):return sorted(rows,key=lambda r:(r.get('role')!='main',int(r.get('source_index') or 0)))


def _source_manifest(rows,*,job):
    from .visual_design_kit_compiler import scoped_source_claims
    metadata=Path(job)/'job.json'
    brand=read_json(metadata).get('brand','') if metadata.is_file() else ''
    shared=set()
    if any(r.get('category_id') in {'bathroom_cabinet','medicine_cabinet'} for r in rows):
        from .asset_manager import read_download_manifest
        from collections import defaultdict
        if (job/'images/download_manifest_v2.json').is_file() and (job/'source/product_family_v3.json').is_file():
            children=read_product_family(job,source_snapshot=True)['family']['children']
            owners=defaultdict(list)
            specs={child['asin']:child.get('specs',{}) for child in children}
            for item in read_download_manifest(job)['rows']:
                if item.get('status')=='ok':
                    owners[item['source_sha256']].append(specs.get(item['child'],{}))
            shared={sha for sha,group in owners.items() if any(
                len({str(v[key]) for v in group if v.get(key) not in (None,'')})>1
                for key in ('number_of_doors','number_of_drawers'))}
    result=[]
    for row in rows:
        visual=row.get('visual_evidence') or {};observation={'status':visual.get('status','failed') if row.get('status')=='success' else 'failed','objects':visual.get('objects') or [],
            'product_features':visual.get('product_features') or [],'product_extent':visual.get('product_extent') or 'none',
            'reference_purposes':visual.get('reference_purposes') or [],'evidence_origin':visual.get('evidence_origin') or '', 'review_fingerprint':visual.get('review_fingerprint') or ''}
        if row.get('source_sha256') in shared:observation['shared_across_configurations']=True
        claims=scoped_source_claims(row,brand)
        result.append({'source_id':f"source_{int(row['source_index']):02d}",'source_index':int(row['source_index']),'role':row['role'],
            'source_path':row['source_path'],'source_sha256':row['source_sha256'],'input_revision_id':row['input_revision_id'],
            'shopping_intent':row.get('shopping_intent') or '','claims':claims,'measurements':row.get('measurements') or [],'observation':observation})
    _validate_source_manifest(result);return result


def _validate_source_manifest(rows):
    if not isinstance(rows,list) or not rows or len({r.get('source_id') for r in rows if isinstance(r,dict)})!=len(rows):raise VisualDesignKitError('Source catalog needs unique identities')
    for row in rows:
        fields={'source_id','source_index','role','source_path','source_sha256','input_revision_id','shopping_intent','claims','measurements','observation'}
        if (set(row)!=fields or type(row['source_index']) is not int or row['source_index']<0
                or row['source_id']!=f"source_{row['source_index']:02d}"):
            raise VisualDesignKitError('Invalid source evidence identity')
        for field in ('source_id','source_path','source_sha256','input_revision_id'):
            if not isinstance(row.get(field),str) or not row[field]:raise VisualDesignKitError('Source identity missing')
        if not isinstance(row.get('claims'),list) or not isinstance(row.get('measurements'),list):raise VisualDesignKitError('Evidence must be lists')
        from .image_reference_context import valid_source_box
        if (any(not isinstance(c,dict) or set(c)-{'label_box'}!={'evidence_id','source_sha256','text','type','confidence'}
                or 'label_box' in c and not valid_source_box(c['label_box'])
                or c['source_sha256']!=row['source_sha256'] or not isinstance(c['evidence_id'],str) or not c['evidence_id'] for c in row['claims'])
                or len({c['evidence_id'] for c in row['claims']})!=len(row['claims'])):
            raise VisualDesignKitError('Claim source binding changed')
        if not isinstance(row['observation'],dict):raise VisualDesignKitError('Source observation must remain a registered record')


def _kit_input_revision(*,child,policy,sources,planner_prompt):
    facts=input_revision_id({'facts':compact_product_facts(child),'claims':compact_product_claims(child)})
    if not policy.get('policy_id'):raise VisualDesignKitError('Image policy identity missing')
    # Audit revision of the inputs; acceptance remains bound to individual roles.
    return input_revision_id({'wire':WIRE_VERSION,'facts':facts,'image_policy':policy['policy_id'],
        'prompt':hashlib.sha256(planner_prompt.encode()).hexdigest(),'sources':[s['input_revision_id'] for s in sources]}),facts


def _planner_source_view(source):
    return {'source_id':source['source_id'],'role_hint':source['role'],'usability':source_usability(source['observation']),
        'evidence_origin':source['observation'].get('evidence_origin'),'objects':source['observation']['objects'],'product_features':source['observation']['product_features'],
        'product_extent':source['observation']['product_extent'],'reference_purposes':source['observation']['reference_purposes'],
        'shared_across_configurations':source['observation'].get('shared_across_configurations',False),
        'claims':_available_claims([source]),
        'caption_locations':{c['evidence_id']:c['label_box'] for c in cleaned_source_claims(source) if c.get('label_box')},
        'measurements':[{'measurement_id':source['source_id']+':'+m['source_occurrence'],
            **{k:m.get(k) for k in ('text','source_label','axis_hint','source_box') if m.get(k) is not None}} for m in source.get('measurements',[])]}


def visual_design_kit_prompt(plugin,facts,policy,source_manifest,design_references=None,brand_brief=None,*,output_inventory,product_claims=(),anchors=None):
    registered=source_manifest
    policy=scope_image_policy(policy, [slot['role'] for slot in output_inventory])
    if anchors is None:anchors={s['source_id'] for s in output_inventory}
    source_manifest=[s for s in registered if source_usability(s['observation'])['status']=='ready']
    targets=authorized_staging_targets(policy,source_manifest)
    schemas=[brief_schema(slot['role'],source_manifest,None,product_claims,design_references,anchor=slot['source_id'],staging_targets=
             authorized_staging_targets(policy,source_manifest,role=slot['role'])) for slot in output_inventory]
    schema=obj({'family_art_direction':art_schema(targets),'image_briefs':array({'anyOf':schemas},0,len(output_inventory))})
    from .measurement_sources import diagram_attribute_fields, diagram_planning_claims
    diagram_fields = diagram_attribute_fields(source_manifest)
    wire_claims = diagram_planning_claims(product_claims, diagram_fields)
    if diagram_fields and 'fact_resolutions' in facts:
        facts = {**facts, 'fact_resolutions': {key: value for key,value in facts['fact_resolutions'].items() if key not in diagram_fields}}
    inventory=[role_requirements(slot['role'],slot['source_id'],source_manifest,product_claims) for slot in output_inventory]
    purposes={slot['role']:slot['purpose'] for slot in inventory if '_' not in slot['role']}
    for slot in inventory:
        if slot['purpose'] == purposes.get(slot['role'].split('_',1)[0]):
            del slot['purpose']
    statement_rule=inventory[0]['statement_rule'] if inventory else ''
    for slot in inventory:slot.pop('statement_rule')
    return ('Plan ONE child gallery as a set. Return its shared art direction and as many complete role briefs as possible, each once. '
        'Prioritize the required main, scene, size and function briefs. Close the JSON object cleanly. Omit an unfinished brief instead of writing a placeholder; the remaining frozen slots receive independent planning requests with the same gallery. '
        'Catalog facts and frozen inventory are program-owned. Inspect the attached originals now. Local gallery roles and OCR are purpose hints and transcribed labels. A catalog subject ID binds the child gallery, not independently verified parts, accessories or quantities. '
        'When one attribute is uncertain, omit that claim and use the same-child photograph for the visible product. Leave a brief unresolved only if its actual product identity or essential operation cannot be established. For a main image compare available appearance photos for clear product surfaces and visible included parts before using a dark lighting demonstration. Your response must use the actual current response_schema; fields never move between levels. Do not echo source_id/SHA/revisions. '
        'Choose palette swatches for this child from its finish and the intended setting. Index them by eligible non-sold staging IDs as #RRGGBB. A swatch can be a dominant tone in one shot and a small accent in another. '
        'Use full group.component IDs in presentation.components. Do not rename a product or included accessory as staging, redefine a target, or put instructions/materials in a color value. '
        'Choose shot components only from the role permissions. A white main keeps its external canvas white; an empty palette is valid. '
        'If a function or size brief lacks readable evidence, including a slot with an empty anchor, when printed evidence is visible you must cite its actual location in unresolved evidence_assessment.read_text with an actual same-child source_id, box [left,top,right,bottom] in 0..1000 and rotation 0,90,270. Request only legible source labels relevant to that slot. '
        'For a supported size diagram with a weight symbol, put its entire inscription (including a second printed unit) and exact original box in evidence_assessment.read_text.printed_weight. Include the mark and all product endpoints in the sent panel. Keep human comparisons separate. '
        'When several originals are attached, the final numbered contact sheet is a gallery index. Read facts and visible details from the indicated original. '
        'evidence_assessment is supported or unresolved. Incomplete evidence needs an exact reason, not a missing role or the enum unsupported. '
        'When the gallery gives one generic product ID, list each retained unit by its location on the original in presentation.visible_instances for mains and scenes. Record excluded units in state only. Insets and staging never count. Confirm presentation scope from visible pixels. Omit optional disputed claims and use available supported functions. '
        'Main and func can use the same photograph for different explicit purposes. Reusing facts is allowed; never omit a role because another image mentions that fact. '
        'Choose the edit base that shows the planned subject and its required states. For a comparison, start with the original showing the change; accessory close-ups support that view. Preserve the assigned view’s evidenced storage, sale configuration and operating state when selecting an equivalent same-child base. Read detail photos for evidence independently of their arrangement on a poster. Isolate compatible details from a different configuration in reference_uses only when the visible mechanism matches; borrow no other product structure or comparison claim. '
        'Use matched_joints to carry the photograph of both mating ends together; an uncertain character omits only the transcription. Keep real demonstrations and product markings; a seller-drawn pointer only identifies the operated part. Specify lighting for each scene. A white main image is people-free. A close-up remains a close-up. If a lifestyle view requires the whole item, select a supplied reference that actually shows it. Do not expose unseen surfaces or hide required parts. '
        'Object IDs mean sold physical instances; repeated insets or assembly steps of one product use its owned parts/crops, not new object IDs. '
        'In retained_object_ids list the source product and included accessories to keep, using observed IDs from the first product source. '
        'Main/scene display_copy is omitted or exactly {title:null,labels:[]}. Bind measurement_ids to the retained child and span. Exclude other variants and their numbers or leaders. A before/after demonstration keeps both evidenced states of this child. Follow each slot purpose for required or optional original annotations. '
        'Keep the value and qualifier of each displayed load label. Do not duplicate quantities as marketing copy. '
        'Keep these captions with their own approved values and omit unrelated or unverified reference text. Check the exact spelling of every planned label. '
        'Explicitly authorized statement: IDs are product specifications, not image measurements. Follow their annotation_mode: text_only permits standalone text only; declared_diagram permits schematic arrows on visible product extents. Preserve subjects, units and qualifiers; no calibrated endpoints, rulers, hidden endpoints or pixel-derived values. Never mix statement IDs with image measurement IDs in one size role. '
        'For each selected OCR label verify the exact number, subject and endpoints on its original image. An empty axis means it was not explicit in the label. Do not select labels whose value or association is unclear. '
        'Apply the supplied role design rules and brand_brief. In audience_and_market describe the buyer and the overall design for this child: material character, light, contrast and how the shots work together. Keep its graphic style coherent. '
        'Allocate buying questions across the frozen roles. Use presentation.state for the evidenced product and its contacts, visual_goal for the first visible subject or action, placement for its destination, and supporting_view for the next detail. Keep text decisions in display_copy. Identify the purpose and state of each supplemental reference. Choose this child’s colors, materials and light together. '
        'Keep relative positions within each physical product or measured view when arranging it on the new canvas. Use only authorized copy. Return one JSON object, no commentary.\n'
        +json.dumps({'category':plugin.category_id,'category_guidance':planner_guidance(plugin.category_id,(s['role'] for s in inventory),policy['main_image_policy']),
            'main_policy':policy['main_image_policy'],'product_identity':facts,'product_facts':wire_claims,
            'staging_permissions':targets,
            'role_purposes':purposes,'statement_rule':statement_rule,'output_inventory':inventory,
            'source_evidence':[_planner_source_view(s) for s in registered],'attachment_map':planning_reference_inputs(registered,anchors=anchors),
            'brand_brief':brand_brief or {},'design_references':[{'reference_id':r['source_id'],'roles':r['roles'],'purpose':r['purpose'],'approved_scope':r['visual_review']['transfer_scope']} for r in design_references or []],
            'policy':effective_design_context(policy,brand_brief or {})['policy'],
            'response_schema':compact_schema(schema)},ensure_ascii=False,separators=(',',':')))


def planning_status(job_dir,plugin,*,child=''):
    """Read-only current contract and original receipt state."""
    job=Path(job_dir).resolve();scope=read_run_scope(job);selected=set(scope['selected_children'])
    if child:
        if child not in selected:raise ValueError('Planning child is outside RunScope')
        selected={child}
    family={c['asin']:c for c in read_product_family(job)['family']['children']}
    plans=read_visual_design_kits(job,plugin=plugin)['children'] if (job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT).is_file() else {}
    sources=_intents_by_child(job,plugin);children=[];rows=[];unresolved=0
    current_context=effective_design_context(compiled_image_policy(plugin),brand_design_brief(job))
    for asin in sorted(selected):
        plan=plans.get(asin);path=journal_path(job,asin)
        state=PlanningJournal(path,child=asin,scope_key=journal_scope(job,asin),initialize=False).read() if path.is_file() else None
        pending=PlanningJournal.pending_request_ids(state or {})
        children.append({'child':asin,'visual_design_kit_id':plan['visual_design_kit_id'] if plan else None,
            'plan_missing':plan is None,'journal_missing':state is None,
            'unresolved_request_ids':pending,
            'original_recovery':{key:PlanningJournal.recovery_status(job,key,state['requests'][key]) for key in pending},
            'local_restorations':[{'decision_id':key,'role':r['role'],'status':r['status'],'proposal_sha256':r['proposal_sha256']}
                                  for key,r in (state or {}).get('restorations',{}).items()],
            'authorization_reconciliation_ids':PlanningJournal.authorization_issues(state or {}),
            'requests':[{key:value for key,value in {'request_id':identity,**r}.items()
                         if key in {'request_id','kind','status','count','physical_count','context','result_path','result_sha256','resolution','response_error','provider_result'}}
                        for identity,r in (state or {}).get('requests',{}).items()]})
        unresolved+=len(pending)
        if plan is None:continue
        manifest=_source_manifest(_ordered_sources(sources.get(asin,[])),job=job)
        claims=compact_product_claims(family[asin],previous=plan,job=job,category_id=plugin.category_id)
        catalog_id=input_revision_id([source_dependency(s) for s in manifest])
        saved_catalog_id=input_revision_id([source_dependency(s) for s in plan['source_references']])
        for brief in plan['image_briefs']:
            role=brief['role'];slot=(state or {}).get('roles',{}).get(role,{})
            draft=deepcopy(slot['draft']) if slot.get('draft') else brief_draft(brief)
            source=next((s for s in manifest if s['source_id']==draft.get('source_id')),{})
            issues=collect_brief_issues(draft,source,plan['family_art_direction'],manifest,plugin.category_id,
                product_claims=claims,design_references=plan['approved_design_references'])
            origin=plan['planner']['role_origins'].get(role);policy_current=None;policy_error=''
            if origin:
                try:policy_current=scoped_design_context(origin_design_context(job,origin,role),[role])==scoped_design_context(current_context,[role])
                except (ValueError,KeyError,TypeError,OSError) as exc:policy_current=False;policy_error=str(exc)[:400]
            rows.append({'child':asin,'role':role,'saved_brief_status':brief['status'],'phase':slot.get('phase','missing'),
                'accepted_role_policy_current':policy_current,'role_policy_error':policy_error,
                'current_role_policy_id':input_revision_id(scoped_design_context(current_context,[role])),
                'draft_origin':'journal' if slot.get('draft') else 'sealed_plan','current_contract_issues':issues,
                'current_evidence_catalog_id':catalog_id,'saved_evidence_catalog_id':saved_catalog_id,
                'evidence_catalog_changed':catalog_id!=saved_catalog_id,
                'unresolved_request_ids':PlanningJournal.pending_request_ids(state or {},[role]),
                'authorization_reconciliation_ids':PlanningJournal.authorization_issues(state or {},[role]),
                'pending_local_action':bool(slot.get('pending_action')),
                'source_measurement_count':sum(len(s['measurements']) for s in manifest),
                'saved_issue':slot.get('issue',{}),'pause':slot.get('pause',{})})
    return {'schema':'planning-status-v1','read_only':True,'remote_lookup_supported':False,'requests_sent':0,
        'plan_artifact_sha256':file_sha256(job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT) if (job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT).is_file() else None,
        'children':children,'roles':rows,'unresolved_request_count':unresolved,
        'missing_plan_children':[c['child'] for c in children if c['plan_missing']],
        'field_invalid_slots':sum(bool(r['current_contract_issues']) for r in rows),
        'slots_with_unresolved_requests':sum(bool(r['unresolved_request_ids']) for r in rows)}


def brief_recovery(job,child,role,owner):
    path=journal_path(job,child);state=read_json(path) if path.is_file() else {};slot=state.get('roles',{}).get(role,{})
    phase=slot.get('phase','needs_source' if owner=='observation' else 'blocked_protocol');problem=slot.get('issue',{});pause=slot.get('pause',{})
    if phase=='budget_exhausted':phase='needs_draft';problem={}
    if pause.get('kind')=='budget':pause={}
    local=phase=='pending_execution' and pause.get('code')!='saved_proposal_authorization_required'
    pending=PlanningJournal.pending_request_ids(state,[role])
    if pending and not local:
        detail=state['requests'][pending[0]].get('response_error')
        if detail:return {'task_status':'blocked','reason_code':'planning_funding_response',
            'next_action':detail['next_action'],'resume_condition':'verified_supplier_disposition','remote_request_allowed':False}
        return {'task_status':'blocked','reason_code':'planning_receipt_unresolved','next_action':'recover_planning_receipt',
            'resume_condition':'verified_original_result_or_explicit_request_disposition','remote_request_allowed':False}
    if PlanningJournal.authorization_issues(state,[role]) and not local:
        return {'task_status':'blocked','reason_code':'planning_recovery_exhausted','next_action':'inspect_planning_disposition',
            'resume_condition':'current_unconsumed_authorization','remote_request_allowed':False}
    authorized=any(PlanningJournal._authorization_current(state,k) and (r['kind']=='plan' or role in r['context'].get('roles',[]))
        for k,r in state.get('requests',{}).items())
    retryable=local or authorized or phase in {'needs_draft','waiting_resource','protocol_incomplete','contract_repairable','needs_policy_confirmation'}
    action=('run_brief' if retryable else 'run_classify' if phase=='needs_source' else
        'authorize_saved_proposal' if pause.get('code')=='saved_proposal_authorization_required' else 'correct_evidence_or_contract')
    return {'task_status':'retryable' if retryable else 'blocked','reason_code':pause.get('code') or problem.get('code') or phase,
        'next_action':action,'resume_condition':'local_capacity_and_bound_pending_action' if local else
        'updated_role_or_provider_ready' if retryable else 'validated_evidence_or_authorization_change'}


def _failure(child,error,*,revision='',terminal=False):
    recovery={};disposition='blocked' if terminal else 'retryable'
    if isinstance(error,Exception):
        from .status import exception_recovery
        disposition,recovery=exception_recovery(error,'brief')
    error=str(error)
    return {'task':{'logical_task_id':logical_task_id('brief',child=child,role='design_kit'),
        'input_revision_id':revision or input_revision_id({'policy':VISUAL_DESIGN_KIT_POLICY_VERSION,'child':child,'error':error}),'child':child,'role':'design_kit',**recovery},
        'failure_owner':'brief','task_status':disposition,'error':error}
