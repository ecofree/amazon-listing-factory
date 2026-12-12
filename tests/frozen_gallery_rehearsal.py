"""Offline reproduction on copies of explicitly supplied frozen image orders."""
import argparse
from collections import Counter
from contextlib import ExitStack, contextmanager
from io import BytesIO
import json
from pathlib import Path
import shutil
from time import perf_counter
from unittest.mock import patch

from PIL import Image, ImageOps
from requests import Response

from core import final_source_intents as classification
from core import image_generation_executor as executor
from core import visual_design_kit as planning
from core.image_response import begin_response, submit_response, save_response
from core.io import file_sha256, read_json, read_jsonl
from core.planning_contract import FIELD_PATHS
from core.plugin import load_plugin
from core.production import JobRunRequest, run_job
from core.release_manifest import build_release_manifest, RELEASE_ARTIFACT
from tests.current_image_contract_fixture import current_art_direction


def wire_response(value):
    reply = Response()
    reply.status_code = 200
    reply._content = json.dumps(value).encode()
    reply._content_consumed = True
    return reply


def planned_role(role, spec, catalog, claims):
    anchor = spec['coverage_anchor']
    if not anchor or anchor not in catalog:
        raise ValueError(f'{role} has no same-child original')
    source = catalog[anchor]
    direction = {'visual_goal': 'Show the source product and preserve its original form.',
                 'product_sources': [anchor], 'measurement_ids': [], 'design_transfer': [],
                 'environment_mode': 'source_setting', 'presentation': {
                     'scope': 'whole_product', 'state': 'Keep the photographed product in its original position.', 'components': []}}
    result = {'role': role, 'image_direction': direction, 'retained_object_ids': ['product'],
              'evidence_assessment': {'status': 'supported', 'reason': 'Use this child gallery original and its bound claims.'}}
    units = next((json.loads(c['text']) for c in claims if c.get('field_path')=='product.fact_resolutions.sold_unit_count'), {})
    if units.get('value')==2 and role=='main':
        direction['presentation']['visible_instances']=[{'location':location,'depicts':'independent_product'}
            for location in ('left tree in the source photo','right tree in the source photo')]
    if role.split('_',1)[0]=='size':
        direction['measurement_ids']=spec['source_measurement_ids']
        if not direction['measurement_ids']:
            raise ValueError('No measurement occurrence on the original size image')
    if role.split('_',1)[0] in {'size','func'}:
        labels=[]
        if role.split('_',1)[0]=='func':
            claim_ids=spec['source_claim_ids']
            available=source['claims']
            if isinstance(available,list):available={r['evidence_id']:r['text'] for r in available}
            import re
            captions=[(k,available[k]) for k in claim_ids if k in available and not re.search(r'\d',available[k])]
            if not captions:raise ValueError('No original supports this function caption')
            label,text=captions[0]
            labels.append({'text':text[:180],'evidence_ids':[label],'target':None})
        result['display_copy']={'title':None,'labels':labels}
    return result


def planner_reply(prompt, images, **kwargs):
    if not images:raise ValueError('Missing original attachments')
    data=json.loads(prompt.split('\n',1)[1]);claims=data['product_facts']
    catalog={s['source_id']:s for s in data['source_evidence']}
    if 'output_inventory' in data:
        art=current_art_direction();art['audience_and_market']='Present the referenced product for a US listing.'
        reply={'family_art_direction':art,'image_briefs':[planned_role(x['role'],x,catalog,claims) for x in data['output_inventory']]}
    else:
        decisions=[]
        for item in data['roles']:
            role=item['role']
            if item['work_kind']=='create_draft':
                decision={'action':'supply_plan','image_brief':planned_role(role,item['slot_requirements'],catalog,claims)}
            elif not item['issues']:
                decision={'action':'accept'}
            else:
                plan=planned_role(role,item['slot_requirements'],catalog,claims)
                updates={}
                for field in item['writable_fields']:
                    value=plan
                    for key in FIELD_PATHS[field]:
                        value=value.get(key) if isinstance(value,dict) else None
                    if value is not None:updates[field]=value
                decision={'action':'patch_plan','field_updates':updates}
            decisions.append({'role':role,**decision})
        reply={'decisions':decisions}
    text=json.dumps(reply)
    kwargs['attempt_observer']({'event':'request_count','physical_request_count':1})
    kwargs['attempt_observer']({'status':'success','provider':'fixture','model':'offline','response_text':text})
    return text


def evidence_snapshot(job):
    paths=sorted((job/'Fianl_pics').rglob('*.png'))
    for root in ('reports/image_responses','reports/paddleocr_vl/requests','reports/visual_design_kit_traces'):
        paths.extend(p for p in (job/root).rglob('*') if p.is_file() and p.suffix not in {'.lock','.tmp'})
    return {p.relative_to(job).as_posix():file_sha256(p) for p in paths}


def negative_plans(job,plugin):
    from copy import deepcopy
    from core.final_source_intents import _local_measurements
    from core.visual_design_kit_compiler import brief_draft,collect_brief_issues
    kits=planning.read_visual_design_kits(job,plugin=plugin)['children']
    plans=[]
    for child,kit in kits.items():
        for brief in kit['image_briefs']:
            origin=kit['planner']['role_origins'][brief['role']]
            basis=planning.verify_role_origin(job,brief,origin,child=child,for_replanning=True)
            plans.append((child,brief_draft(brief),basis))
    first=next(iter(kits));results={}
    for change,target in [('foreign original','scene'),('single unit plus inset','main'),('conflicting span','size')]:
        blocked=[]
        for child,draft,basis in deepcopy(plans):
            sources=basis['sources'];direction=draft['image_direction']
            source=next(s for s in sources if s['source_id']==draft['source_id'])
            if child==first and draft['role']==target:
                base=next(s for s in sources if s['source_id']==direction['product_sources'][0])
                if target=='scene':
                    base['observation']['variant_identity']={'status':'contradiction'}
                elif target=='main':
                    # Exercise the two-unit contract independently of this family's actual sale quantity.
                    quantity=next(c for c in basis['claims'] if c['field_path']=='product.fact_resolutions.sold_unit_count')
                    quantity['text']=json.dumps({'field':'sold_unit_count','status':'confirmed','value':2})
                    direction['presentation']['visible_instances']=[{'location':'left','depicts':'independent_product'},
                                                                  {'location':'inset','depicts':'detail_of_product'}]
                else:
                    selected=direction['measurement_ids'][0]
                    sid,occ=selected.split(':',1);ref=next(s for s in sources if s['source_id']==sid)
                    span=next(m for m in ref['measurements'] if m['source_occurrence']==occ)
                    span.update(source_label='Overall tree height',axis_hint='height')
                    other=_local_measurements(['Overall tree height 99 in'])[0]
                    ref['measurements'].append({**other,'source_label':span['source_label'],'source_occurrence':'conflicting-second-span'})
            issues=collect_brief_issues(draft,source,basis['art'],sources,plugin.category_id,product_claims=basis['claims'],
                                        design_references=basis['design_references'])
            if issues:blocked.append((child,draft['role'],issues[0]['message']))
        assert [(child,role) for child,role,_ in blocked]==[(first,target)],(change,blocked)
        results[change]={'affected':blocked,'unaffected':len(plans)-len(blocked)}
    return results


def hydrate_recorded_ocr(job,capture):
    # Install only the same raw input's genuine receipts in this disposable copy.
    # Keep pending originals pending so the ordinary resident must consume its own GET.
    from core.image_role_ocr import PADDLEOCR_RECEIPTS
    from core.io import write_jsonl
    rel=Path(PADDLEOCR_RECEIPTS)
    artifact='reports/'+classification.FINAL_SOURCE_INTENT_ARTIFACT
    existing=read_jsonl(job/artifact);new={(r['child'],r['source_index'],r['source_sha256']):r for r in read_jsonl(capture/artifact)}
    for source in (capture/rel.parent).rglob('*'):
        if source.is_file() and not source.name.endswith('.lock'):
            path=job/source.relative_to(capture)
            if not path.exists():path.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(source,path)
    for row in existing:
        current=new[(row['child'],row['source_index'],row['source_sha256'])]['ocr_evidence']
        old=row['ocr_evidence']
        if current.get('job_id') and (not old.get('job_id') or old.get('available') and old['job_id']!=current['job_id']):
            row['ocr_evidence']=current
    write_jsonl(job/artifact,existing)


@contextmanager
def offline_services(submitted,lookups,recorded,protected):
    def image_transport(**kw):
        audit=kw['request_audit'];logical=audit['logical_task_id']
        from core.status import logical_task_id
        protected_ids={logical_task_id('generate',child=k.split('/')[0],role=k.split('/')[1]) for k in protected}
        if logical in protected_ids:raise AssertionError('Attempted to resend an existing image: '+logical)
        submitted[logical]+=1
        receipt=begin_response(kw['response_directory'],provider=kw['provider_name'],audit=audit)
        from core.api_registry import image_provider_physical_identity
        provider=image_provider_physical_identity(kw['provider_name'])
        audit.update(model=provider['model'],endpoint=provider['url'],inputs=[
            {'original_sha256':file_sha256(path),'sent_sha256':file_sha256(path)} for path in kw['image_input_paths']])
        submit_response(receipt,audit)
        with Image.open(kw['image_input_paths'][0]) as im:
            output=BytesIO();ImageOps.pad(im.convert('RGB'),(1600,1600),color='white').save(output,format='PNG')
        save_response(receipt,output.getvalue(),audit)
        return receipt
    def status(url,**kwargs):
        job_id=url.rsplit('/',1)[-1]
        lookups.append(job_id)
        if job_id not in recorded:raise AssertionError('Original OCR receipt is absent from the supplied audit')
        return wire_response({'data':{'jobId':job_id,'state':'done','resultUrl':{'jsonUrl':'https://fixture.invalid/'+job_id}}})
    def result(method,url,**kwargs):
        assert method=='GET'
        lines=recorded[url.rsplit('/',1)[-1]]['lines']
        blocks=[{'block_label':'text','block_content':line} for line in lines]
        return wire_response({'result':{'layoutParsingResults':[{'prunedResult':{'parsing_res_list':blocks}}]}})
    with ExitStack() as s:
        def mock(name,**kwargs):return s.enter_context(patch(name,**kwargs))
        mock('socket.socket.connect',side_effect=AssertionError('Offline rehearsal attempted a network connection'))
        mock('core.image_role_ocr.requests.post',side_effect=AssertionError('Original OCR was submitted again'))
        mock('core.image_role_ocr.requests.get',side_effect=status)
        mock('core.image_role_ocr.request_public_url',side_effect=result)
        mock('core.image_role_ocr.assert_response_peer_public')
        mock('core.visual_design_kit.gemini_stream_generate',side_effect=planner_reply)
        mock('core.planning_feedback.gemini_stream_generate',side_effect=planner_reply)
        mock('core.image_generation_executor.generate_with_provider_retries',side_effect=image_transport)
        mock('core.image_generation_executor.reserve_image')
        mock('core.image_generation_executor.release_image')
        yield


def replacement_worker(database,key,recorded,protected,trace):
    from core import production_batch as batch
    from core.batch_ledger import BatchLedger
    import os
    ledger=BatchLedger(database);requests=Counter();lookups=[]
    claimed=ledger.claim(ttl=600,key=key)
    assert claimed and ledger.claim(ttl=600,key=key) is None
    with offline_services(requests,lookups,recorded,protected):
        try:batch._worker(database,key,claimed['lease'])
        finally:batch._settle(ledger,claimed)
    trace.write_text(json.dumps({'pid':os.getpid(),'submissions':requests,'lookups':lookups}),'utf-8')


def rehearse(original, dest, recorded, expected, capture=None):
    started=perf_counter()
    before=evidence_snapshot(original)
    job=Path(shutil.copytree(original,dest/original.name))
    if capture:hydrate_recorded_ocr(job,capture/original.name)
    plugin=load_plugin(read_json(job/'job.json')['category_id'])
    original_manifest=job/'reports'/RELEASE_ARTIFACT
    initial=read_json(original_manifest)['rows'] if original_manifest.exists() else []
    protected={r['child']+'/'+r['role']:r['candidate_sha256'] for r in initial if r['final_decision']=='approved'}
    consumed=[]
    if original.name.startswith('B0GF2357FX_'):
        from core.image_prompt_compiler import image_branch_currentness
        from core.planning_identity import consumed_source_ids
        key={('B0DCBRXCMG','func')};kit=planning.read_visual_design_kits(job,plugin=plugin)['children']['B0DCBRXCMG']
        brief=next(b for b in kit['image_briefs'] if b['role']=='func')
        consumed=sorted(consumed_source_ids(brief,kit['source_references']))
        assert consumed==['source_05','source_07']
        check=lambda:image_branch_currentness(job,plugin,task_keys=key)[0]
        assert check() and check()
        for sid in ('source_00','source_07'):
            path=job/next(s['source_path'] for s in kit['source_references'] if s['source_id']==sid)
            data=path.read_bytes()
            try:
                path.write_bytes(data+b'changed source hash')
                assert check()==(sid not in consumed),sid
            finally:path.write_bytes(data)
    submitted=Counter();lookups=[];wakes=[]
    with offline_services(submitted,lookups,recorded,protected):
        import os,threading,psutil
        from core import production_batch as batch
        from core.batch_ledger import BatchLedger,IMAGE_TEST,workspace_ledger_path
        from core.run_scope import read_run_scope
        database=workspace_ledger_path()
        if not database.is_relative_to(dest):raise ValueError('Run in the isolated installation under --output, with its own canonical worker ledger')
        ledger=BatchLedger(database)
        if not database.is_file():ledger.create(policy={'workers':1,'max_attempts':1},source_revision=batch.production_revision())
        metadata=read_json(job/'job.json');scope=read_run_scope(job);config=metadata['config_path']
        spec={'purpose':IMAGE_TEST,'category':plugin.category_id,'seed_asin':metadata['seed_asin'],
              'child_ids':scope['selected_children'],'config_path':config,'config_semantics_sha256':batch.configuration_revision(config),
              'stages':['classify','brief','generate']}
        record=ledger.enqueue(spec,job);key=record['id'];ledger.initialized(key)
        first=ledger.claim(ttl=600,key=key)
        ledger.complete(first,state='exception',reason='Waiting for the original source receipts')
        ledger.heartbeat(f'{os.getpid()}:{psutil.Process().create_time()}')
        stop=threading.Event()
        def poll():
            batch._poll_source_receipts(ledger,ledger.rows(),stop)
        def work():
            claimed=ledger.claim(ttl=600,key=key)
            assert claimed and ledger.claim(ttl=600,key=key) is None,'Only one live lease may consume a wake'
            with patch.dict(os.environ):
                ledger.attach_process(claimed,os.getpid(),psutil.Process().create_time())
                os.environ.update(FACTORY_BATCH_DB=str(database),FACTORY_BATCH_JOB=key,FACTORY_BATCH_LEASE=claimed['lease'])
                request=JobRunRequest(job_dir=job,plugin=plugin,all_generation_tasks=True,workers=2)
                run_job(request,stages=['classify','brief','generate'])
                release=build_release_manifest(job_dir=job,plugin=plugin)
                if release['production_task_completion']['full_image_delivery_complete']:
                    counts=dict(submitted)
                    run_job(request,stages=['generate'])
                    assert dict(submitted)==counts,'Second invocation repeated a generation request'
                batch._settle(ledger,claimed)
                return release
        poll()
        wakes.extend((i['child'],i['role'],i['source_index']) for i in ledger.revision_intents(key))
        replacement_pid=None
        if wakes:
            from multiprocessing import get_context
            trace=dest/(original.name+'-restart.json')
            proc=get_context('spawn').Process(target=replacement_worker,args=(database,key,recorded,protected,trace))
            proc.start();proc.join(300)
            if proc.is_alive():proc.terminate();proc.join()
            assert proc.exitcode==0,'Replacement worker failed on the persisted OCR queue'
            completed=read_json(trace);replacement_pid=completed['pid'];assert replacement_pid!=os.getpid()
            submitted.update(completed['submissions']);lookups.extend(completed['lookups'])
            resumed=build_release_manifest(job_dir=job,plugin=plugin)
            for child,role,index in wakes:
                if role=='size' and index==1 and child in {'B0HFMZTHRL','B0HKSHWRTC'}:
                    assert any(r['child']==child and r['role']==role and r['final_decision']=='approved' for r in resumed['rows']), (child,role,'original OCR wake did not deliver')
            before_replay=dict(submitted)
            poll()
            assert dict(submitted)==before_replay,'Repeated OCR event must not submit an image'
        ledger.requeue(key,review_revision='explicit-frozen-scope',explicit=True)
        release=work()
    from core.run_scope import read_run_scope
    frozen=read_run_scope(job)['selected_children']
    target={child:{int(i):role for i,role in indices.items()} for child,indices in expected.items() if child in frozen}
    observed={(r['child'],r['source_index']):r for r in release['source_inventory_coverage']['rows']}
    assert set(target)==set(frozen) and set(observed)=={(c,i) for c,indices in target.items() for i in indices},'Every frozen original must be visible'
    gaps=[{'child':c,'index':i,'status':r['status']} for (c,i),r in observed.items()
          if r['status'] not in {'covered','reference_only','excluded_wrong_variant'} or
          (target[c][i]!='context' and target[c][i] not in {x.split('_',1)[0] for x in r.get('image_task_roles',[])})]
    assert not gaps or not release['production_task_completion']['full_image_delivery_complete'],'Missing original silently accepted'
    for name,digest in before.items():
        if name.startswith(('reports/image_responses/','reports/paddleocr_vl/requests/','Fianl_pics/')):
            assert file_sha256(job/name)==digest,'Original receipt or delivery changed in rehearsal: '+name
    for row in release['rows']:
        key=row['child']+'/'+row['role']
        if key in protected:
            assert row.get('candidate_sha256')==protected[key],f'Existing candidate changed: {key}'
    assert before==evidence_snapshot(original),'Original order or its receipts changed'
    negatives=negative_plans(job,plugin) if plugin.category_id=='artificial_tree' and all(r['final_decision']=='approved' for r in release['rows']) else {}
    return {'order':original.name,'seconds':round(perf_counter()-started,2),'original_images':len(protected),'negative_plans':negatives,'source_gaps':gaps,'full_delivery':release['production_task_completion']['full_image_delivery_complete'],
            'verified_copy_dependencies':consumed,
            'original_file_hashes_verified':len(before),'original_ocr_gets':lookups,'source_wakes':[(w[0],w[1],w[2]) for w in wakes],'replacement_worker_pid':replacement_pid,
            'image_submissions':dict(submitted),'slots':[{'child':r['child'],'role':r['role'],'decision':r['final_decision'],
            'reason':r.get('task_error',''),'candidate_sha256':r.get('candidate_sha256','')} for r in release['rows']]}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--orders',nargs='+',type=Path,required=True)
    parser.add_argument('--ocr-audit',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--expectations',type=Path,required=True)
    parser.add_argument('--captured-sources',type=Path)
    args=parser.parse_args();args.output.mkdir(parents=True,exist_ok=True)
    records={r['job_id']:r for r in read_json(args.ocr_audit)}
    results=[]
    for order in args.orders:
        result=rehearse(order.resolve(),args.output,records,read_json(args.expectations),args.captured_sources);results.append(result)
        print(order.name,Counter(r['decision'] for r in result['slots']),flush=True)
        (args.output/'results.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
    if not all(o['full_delivery'] for o in results):raise SystemExit(1)


if __name__=='__main__':
    main()
