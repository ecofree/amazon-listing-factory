"""Visual planning from one original photograph per child."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor,as_completed
from contextvars import copy_context

import os,time,uuid
from pathlib import Path
from threading import Lock
from .io import read_json, read_image_inventory, write_json, write_jsonl, file_sha256, write_bytes_atomic
from .paths import resolve_job_owned_path
from .plugin import ProductPlugin
from .product_family import read_product_family
from .final_source_intents import selected_task_source_intents
from .run_scope import read_run_scope,requested_image_slots,execution_children
from .required_role_policy import required_role_policy
from .status import input_revision_id,logical_task_id
from .progress_trace import record_progress
from .text_evidence import has_bad_encoding,us_measurement_text
from .vision_gemini_client import gemini_stream_generate
from .image_task_inputs import initial_output_inventory, _role_sources, visual_identity
from .design_reference_library import brand_design_brief
from .visual_semantics import source_fact_records,_attempt_trace
from .measurement_sources import claim_scope,statement_anchors
from .planning_identity import journal_scope
from .planning_journal import PlanningJournal,journal_path

VISUAL_DESIGN_KIT_SCHEMA_VERSION='visual-design-kit-v22'
VISUAL_DESIGN_KIT_POLICY_VERSION='single-subject-style-v1'
VISUAL_DESIGN_KIT_ARTIFACT='visual_design_kits_v22.jsonl'
_INCLUDED_FIELDS={'included components','included items','included in the box'}
STYLE_PROMPT=(
    'Design a shared presentation style for a set of marketplace images. Use the single photograph to choose a '
    'complementary palette with hex codes for backgrounds and accents, supporting textures, light, mood, '
    'typography and graphic language. Keep the product visually distinct from the surroundings. '
    'Describe only the presentation, without naming or describing the product, its parts, colors, materials, '
    'quantity or capabilities. Lighting and reflections can mislead. The catalog identity is context only. '
    'Return one concise paragraph in English, without per-image plans, layouts or sales copy.'
)


class VisualDesignKitError(RuntimeError):pass


def require_current_plan_contract(job,*,active_projection=None,children=()):
    from .image_tasks import require_settled_image_projection
    require_settled_image_projection(job,active=active_projection)


def _source_manifest(rows,*,job=None):
    shared=set()
    if job and any(r.get('category_id') in {'bathroom_cabinet','medicine_cabinet'} for r in rows):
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
    return [dict(source_id=f"source_{int(row['source_index']):02d}",
                 observation={**(row.get('visual_evidence') or {}),
                              'shared_across_configurations':row.get('source_sha256') in shared},
                 **{k:row.get(k) for k in ('source_index','role','source_path','source_sha256','input_revision_id',
                       'shopping_intent','claims','measurements','trusted_text')}) for row in rows]


def style_input(sources,inventory,brand,*,child,product_type):
    photos=_role_sources(sources,'main')
    primary=next((s['source_id'] for s in inventory if s['role']=='main'),None)
    anchor=next((s for s in photos if s['source_id']==primary),None)
    if not anchor:
        if not photos:raise VisualDesignKitError('needs_source: no eligible product photograph for the child design')
        anchor=photos[0]
    import json
    prompt=STYLE_PROMPT+' Catalog identity: '+json.dumps(visual_identity(child,product_type),ensure_ascii=False,sort_keys=True)
    brief={k:v for k,v in brand.items() if v}
    if brief:
        prompt+=' Brand style preferences only: '+json.dumps(brief,ensure_ascii=False,sort_keys=True)
    return {'source_id':anchor['source_id'],'source_sha256':anchor['source_sha256'],
            'source_path':anchor['source_path'],'prompt':prompt}


def _design(job,asin,packet,deadline):
    source=resolve_job_owned_path(job,packet['source_path'])
    if file_sha256(source)!=packet['source_sha256']:raise VisualDesignKitError('Subject photograph changed')
    journal=PlanningJournal(journal_path(job,asin),child=asin,scope_key=journal_scope(job,asin))
    key=input_revision_id(packet)
    journal.reconcile_requests(job)
    # A crash between the transport receipt and the kit write must not buy a second style.
    for identity,receipt in reversed(journal.read()['requests'].items()):
        ctx=receipt['context']
        if receipt['status']!='received' or ctx.get('initial_key')!=key or receipt.get('resolution'):continue
        trace=resolve_job_owned_path(job,ctx['trace'])
        _,_,text=journal._original_reply(identity,job,trace)
        break
    else:
        trace=journal.path.parent/('style-'+uuid.uuid4().hex)
        trace.mkdir(parents=True)
        inputs=trace/'initial_inputs.json'
        write_json(inputs,packet)
        prompt=packet['prompt']
        def invoke(identity,dispatch,provider):
            (dispatch/'request.txt').write_text(prompt,encoding='utf-8')
            def observe(event):
                if event.get('event')=='request_count':journal.physical(identity,event['physical_request_count'])
                if event.get('status'):record_progress(job,'visual_design_kit_provider_attempt',child=asin,provider=event.get('provider',''),model=event.get('model',''),status=event.get('status'))
            _,record=_attempt_trace(dispatch/'attempts.json',observer=observe)
            return gemini_stream_generate(prompt,[source],client_scope='visual_planning',attempts=1,
                preferred_client_name=provider,deadline_monotonic=deadline,max_output_tokens=8192,
                attempt_observer=record,request_id='visual-plan:'+identity)
        identity,trace,text=journal.execute_request('plan',job=job,trace=trace,context={

            'initial_key':key,'initial_inputs_path':inputs.relative_to(job).as_posix(),
            'initial_inputs_sha256':file_sha256(inputs)},invoke=invoke,deadline=deadline)
    path=trace/'provider_response.txt'
    if not text.strip():raise VisualDesignKitError('Received an empty visual direction')
    if not path.is_file():write_bytes_atomic(path,text.encode('utf8'))
    if path.read_text(encoding='utf8').strip()!=text.replace('\r\n','\n').strip():
        raise VisualDesignKitError('Style response differs from original receipt')
    relative=path.relative_to(job).as_posix()
    digest=file_sha256(path)
    journal.settle(identity,result_path=relative,result_sha256=digest)
    return {'style':text.replace('\r\n','\n').strip()},{'request_id':identity,'request_fingerprint':key,
        'response_path':relative,'response_fingerprint':digest}


def _project(job,plugin,child,sources,previous):
    manifest=_source_manifest(_ordered_sources(sources),job=job)
    claims=compact_product_claims(child,previous=previous,job=job,category_id=plugin.category_id,sources=manifest)
    inventory=current_output_inventory(job,plugin,read_run_scope(job),previous,sources,claims=claims)
    packet=style_input(manifest,inventory,brand_design_brief(job),child=child,product_type=plugin.category_id)
    row={'schema_version':VISUAL_DESIGN_KIT_SCHEMA_VERSION,'policy_version':VISUAL_DESIGN_KIT_POLICY_VERSION,
         'category_id':plugin.category_id,'child':child['asin'],'source_references':manifest,
         'product_claims':claims,'output_inventory':inventory,'style_input':packet}
    row['input_revision_id']=input_revision_id(row)
    return row


def build_visual_design_kits(*,job_dir,plugin:ProductPlugin,workers=4,deadline_monotonic=None,work_children=()):
    job=Path(job_dir).resolve()
    selected=execution_children(job,work_children)
    require_current_plan_contract(job)
    family=read_product_family(job,fact_children=selected)
    children=[c for c in family['family']['children'] if c['asin'] in selected]
    intents=_intents_by_child(job,plugin,children=selected)
    issues=[]
    previous=_read_previous(job,plugin.category_id,children=selected,issues=issues)
    invalid={issue['child']:issue['reason'] for issue in issues}
    lock=Lock()
    result={};failures=[_failure(asin,error,terminal=True) for asin,error in invalid.items()]
    def build_one(child):
        asin=child['asin']
        row=_project(job,plugin,child,intents.get(asin,[]),previous.get(asin))
        if not row['output_inventory']:raise VisualDesignKitError('No applicable gallery role in this scope')
        art,planner=_design(job,asin,row['style_input'],deadline_monotonic or time.monotonic()+300)
        row.update(family_art_direction=art,planner=planner,family_design_id=input_revision_id(art))
        row['visual_design_kit_id']=input_revision_id(row)
        with lock:
            write_jsonl(job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT,[row],replace_children={asin})
        record_progress(job,'visual_design_kit_persisted',child=asin,input_revision=row['input_revision_id'])
        return asin,row,[]
    try:
        cap=max(1,min(4,int(os.environ.get('AMAZON_FACTORY_VISUAL_PLANNER_WORKERS') or 2)))
    except ValueError:cap=2
    with ThreadPoolExecutor(max_workers=max(1,min(workers or cap,cap,len(children) or 1))) as pool:
        futures={pool.submit(copy_context().run,build_one,c):c['asin'] for c in children if c['asin'] not in invalid}
        for future in as_completed(futures):
            asin=futures[future]
            try:_,row,issues=future.result()
            except Exception as exc:row,issues=None,[_failure(asin,exc,terminal=True)]
            if row:result[asin]=row
            failures.extend(issues)
    return {'schema_version':VISUAL_DESIGN_KIT_SCHEMA_VERSION,'children':result,'tasks':list(result.values()),'failures':failures}



def _read_previous(job,category_id,*,children=None,issues=None):
    path=job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT
    if not path.is_file():return {}

    def validate(row):
        asin=row['child']
        if (row.get('schema_version')!=VISUAL_DESIGN_KIT_SCHEMA_VERSION
                or row.get('policy_version')!=VISUAL_DESIGN_KIT_POLICY_VERSION
                or row['visual_design_kit_id']!=input_revision_id({k:v for k,v in row.items() if k!='visual_design_kit_id'})):
            raise VisualDesignKitError('Invalid child design seal: '+asin)
        planner=row['planner']
        journal=PlanningJournal(journal_path(job,asin),child=asin,scope_key=journal_scope(job,asin),initialize=False)
        receipt=journal.read()['requests'][planner['request_id']]
        raw=resolve_job_owned_path(job,planner['response_path'])
        _,_,original=journal._original_reply(planner['request_id'],job,resolve_job_owned_path(job,receipt['context']['trace']))
        if (receipt['status']!='received' or receipt['context']['initial_key']!=input_revision_id(row['style_input'])
                or planner['response_fingerprint']!=file_sha256(raw) or original.replace('\r\n','\n').strip()!=row['family_art_direction']['style']
                or raw.read_text(encoding='utf8').strip()!=row['family_art_direction']['style']):
            raise VisualDesignKitError('Original style receipt changed: '+asin)
    rows,errors=read_image_inventory(path,validate,category_id=category_id,children=children,child_role='design_kit')
    if errors:
        if issues is not None:
            issues.extend(errors)
        elif not children or any(e['child'] for e in errors):
            raise VisualDesignKitError(errors[0]['reason'])
    return {row['child']:row for row in rows}


def read_visual_design_kits(job_dir,*,plugin=None,children=None):
    job=Path(job_dir).resolve()
    children=_read_previous(job,plugin.category_id if plugin else '',children=children)
    return {'schema_version':VISUAL_DESIGN_KIT_SCHEMA_VERSION,'children':children,'tasks':list(children.values())}


def visual_design_kits_current(job,plugin):
    try:
        selected=execution_children(job,())
        previous=_read_previous(job,plugin.category_id,children=selected)
        intents=_intents_by_child(job,plugin,children=selected)
        children=read_product_family(job,fact_children=selected)['family']['children']
        return all(c['asin'] in previous and
            _project(job,plugin,c,intents.get(c['asin'],[]),previous[c['asin']])['input_revision_id']==previous[c['asin']]['input_revision_id']
            for c in children if c['asin'] in selected)
    except (OSError,ValueError,RuntimeError,KeyError):return False


def current_output_inventory(job,plugin,scope,kit,sources,*,claims=None,child=None):
    # Planning, OCR arrival and roster checks use the same current statement bindings.
    counts=required_role_policy(plugin).counts
    previous=kit if kit and kit.get('output_inventory') else None
    if claims is None and previous:
        if child is None:
            family=read_product_family(job,fact_children={kit['child']})['family']
            child=next(c for c in family['children'] if c['asin']==kit['child'])
        claims=compact_product_claims(child,previous=kit,job=job,category_id=plugin.category_id,
                                      sources=_source_manifest(_ordered_sources(sources),job=job))
    return initial_output_inventory(sources,previous=previous,job=job,
            statement_sources=statement_anchors(claims or []),requested_counts=counts,
            requested_roles=requested_image_slots(scope,counts))


def production_gallery_current(job,plugin,child):
    row=_read_previous(job,plugin.category_id,children={child},issues=[]).get(child)
    sources=_intents_by_child(job,plugin,children={child}).get(child,[])
    return bool(row and current_output_inventory(job,plugin,read_run_scope(job),row,sources)==row['output_inventory'])


def compact_product_claims(child,*,previous=None,job=None,category_id='',sources=()):
    rows=[];seen=set();verified_raw=None
    facts=source_fact_records(child)
    if job is not None and (Path(job)/'job.json').is_file():
        decision=read_json(Path(job)/'job.json').get('image_size_decisions',{}).get(child.get('asin'))
        if decision:facts['product.image_size_decision']=decision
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
                    verified_raw=(raw,path.relative_to(Path(job).resolve()).as_posix(),digest)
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
        for statement in current_statement_bindings(job,child,category_id,sources=sources,verified_raw=verified_raw,facts=facts):
            target=next((r for r in rows if r['field_path']==statement['field_path']),None)
            if target is not None:target.setdefault('measurement_statements',[]).append(statement)
    return rows


def _intents_by_child(job,plugin,*,children=None):
    groups={}
    for row in selected_task_source_intents(job,plugin=plugin,children=children,include_excluded=True):groups.setdefault(row['child'],[]).append(row)
    return groups


def _ordered_sources(rows):return sorted(rows,key=lambda r:(r.get('role')!='main',int(r.get('source_index') or 0)))


def planning_status(job_dir,plugin,*,child=''):
    """Read-only current contract and original receipt state."""
    job=Path(job_dir).resolve();scope=read_run_scope(job);selected=set(scope['selected_children'])
    if child:
        if child not in selected:raise ValueError('Planning child is outside RunScope')
        selected={child}
    issues=[]
    plans=_read_previous(job,plugin.category_id,children=selected,issues=issues)
    children=[];rows=[];unresolved=0
    for asin in sorted(selected):
        plan=plans.get(asin);path=journal_path(job,asin)
        state=None
        if path.is_file():
            try:state=PlanningJournal(path,child=asin,scope_key=journal_scope(job,asin),initialize=False).read()
            except (OSError,ValueError,RuntimeError,KeyError) as exc:
                issues.append({'child':asin,'reason':str(exc)})
        pending=PlanningJournal.pending_request_ids(state or {})
        unreadable=[k for k,r in (state or {}).get('requests',{}).items()
                    if r.get('protocol_error') and not r.get('resolution')]
        children.append({'child':asin,'visual_design_kit_id':plan['visual_design_kit_id'] if plan else None,
            'plan_missing':plan is None,'journal_missing':state is None,
            'unresolved_request_ids':pending,
            'original_recovery':{key:PlanningJournal.recovery_status(job,key,state['requests'][key]) for key in pending+unreadable},
            'authorization_reconciliation_ids':PlanningJournal.authorization_issues(state or {}),
            'requests':[{key:value for key,value in {'request_id':identity,**r}.items()
                         if key in {'request_id','kind','status','count','physical_count','context','result_path','result_sha256','resolution','response_error','provider_result'}}
                        for identity,r in (state or {}).get('requests',{}).items()]})

        unresolved+=len(pending)
        if not plan:continue
        rows.extend({'child':asin,**slot} for slot in plan['output_inventory'])
    return {'schema':'planning-status-v1','read_only':True,'remote_lookup_supported':False,'requests_sent':0,
        'plan_artifact_sha256':file_sha256(job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT) if (job/'reports'/VISUAL_DESIGN_KIT_ARTIFACT).is_file() else None,
        'children':children,'roles':rows,'issues':issues,'unresolved_request_count':unresolved,
        'missing_plan_children':[c['child'] for c in children if c['plan_missing']]}


def _failure(child,error,*,revision='',terminal=False):
    recovery={};disposition='blocked' if terminal else 'retryable'
    if isinstance(error,Exception):
        from .status import exception_recovery
        disposition,recovery=exception_recovery(error,'brief')
    error=str(error)
    return {'task':{'logical_task_id':logical_task_id('brief',child=child,role='design_kit'),
        'input_revision_id':revision or input_revision_id({'policy':VISUAL_DESIGN_KIT_POLICY_VERSION,'child':child,'error':error}),'child':child,'role':'design_kit',**recovery},
        'failure_owner':'brief','task_status':disposition,'error':error}
