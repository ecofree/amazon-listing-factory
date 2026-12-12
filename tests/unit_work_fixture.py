"""Full goals, bounded execution units, and shared closing-capacity accounting."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def verify_fetch_unit(test):
    from core.job import create_job
    from core.plugin import load_plugin
    from core.source_fetch import apify
    from core.run_scope import ensure_run_scope
    from tests.continuity_flow_fixture import raw_product
    asins=['B000000001','B000000002','B000000003'];calls=[]
    class Client:
        def fetch_product(self,asin):calls.append(asin);return raw_product(asin,asins)
    with TemporaryDirectory() as tmp:
        plugin=load_plugin('bathroom_cabinet')
        job=create_job(plugin=plugin,seed_asin=asins[0],brand='Fixture',seller_id='fixture',sku_prefix='UNIT',out_root=tmp)
        with patch.object(apify,'load_env',return_value={'APIFY_TOKEN':'synthetic','APIFY_ACTOR_ID':'synthetic'}),patch.object(apify,'ApifyClient',return_value=Client()):
            first=apify.fetch_family(job_dir=job,plugin=plugin,limit_children=1)
            test.assertEqual(3,first['source']['expected_child_count'])
            test.assertEqual([asins[0]],[r['asin'] for r in first['family']['children']])
            test.assertEqual(set(asins[1:]),{r['asin'] for r in first['source']['child_fetch_errors']})
            scope=ensure_run_scope(job_dir=job,production=True)
            second=apify.fetch_family(job_dir=job,plugin=plugin,work_children=(asins[1],))
            test.assertEqual([asins[0],asins[1]],calls)
            test.assertEqual(3,second['source']['expected_child_count'])
            test.assertEqual(set(asins[:2]),{r['asin'] for r in second['family']['children']})
            test.assertEqual([asins[2]],[r['asin'] for r in second['source']['child_fetch_errors']])
            current=ensure_run_scope(job_dir=job,production=True)
            test.assertEqual(scope['selected_children'],current['selected_children'])
            test.assertEqual(scope['selected_sources'][asins[0]],current['selected_sources'][asins[0]])

        from core.production import JobRunRequest, _run_stage
        from core.schema import SchemaValidationError
        from core.release_manifest import build_release_manifest, release_submit_ready
        job=create_job(plugin=plugin,seed_asin=asins[0],brand='Fixture',seller_id='fixture',sku_prefix='BADSEED',out_root=Path(tmp)/'badseed')
        calls.clear()
        def no_seed_image(asin):
            calls.append(asin)
            raw=raw_product(asin,asins)
            if asin==asins[0]:raw['images']=[]
            return raw
        with patch.object(apify,'load_env',return_value={'APIFY_TOKEN':'synthetic','APIFY_ACTOR_ID':'synthetic'}),patch.object(apify,'ApifyClient') as client:
            client.return_value.fetch_product.side_effect=no_seed_image
            for options in ({'production':True,'child_ids':(asins[0],)}, {'limit':1},
                            {'production':True,'first_ready_source':True,'deadline_monotonic':0}):
                with test.assertRaisesRegex(SchemaValidationError,'reference_images'):
                    _run_stage('fetch',request=JobRunRequest(job,plugin,resume=True,**options))
            test.assertEqual([asins[0]],calls)
            family=_run_stage('fetch',request=JobRunRequest(job,plugin,production=True,resume=True,first_ready_source=True))
            test.assertEqual(asins[:2],calls)
            test.assertEqual([asins[1]],[child['asin'] for child in family['family']['children']])
            test.assertEqual({asins[0]:'failed',asins[2]:'deferred'},{r['asin']:r['status'] for r in family['source']['child_fetch_errors']})
            test.assertEqual(set(asins),set(ensure_run_scope(job_dir=job,production=True)['selected_children']))
            test.assertFalse(release_submit_ready(build_release_manifest(job_dir=job,plugin=plugin)))


def verify_copy_units(test):
    from tests.continuity_flow_fixture import fresh_family
    from core import copy_polish as copy
    from core.run_scope import ensure_run_scope
    from core.io import read_json
    calls=[]
    def rewrite(**kwargs):
        calls.append(kwargs['request_owners'])
        return {'title':'Wall Mounted Bathroom Cabinet','item_highlights':[] if kwargs['row_type']=='Parent' else ['Wall Mounted Storage','Adjustable Shelf'],
            'bullets':['Wall mounted storage for compact rooms','Adjustable shelf supports varied item heights','Doors keep everyday items organized',
                       'Painted wood surface for bathroom storage','Cabinet storage keeps essentials within reach'],
            'description':'Bathroom cabinet with an adjustable shelf.','provider':'synthetic','model':'synthetic',
            'request_fingerprint':kwargs['expected_request_fingerprint']}
    with fresh_family() as (job,plugin,family):
        ensure_run_scope(job_dir=job,production=True)
        with patch.object(copy,'load_template_env',return_value={}),patch.object(copy,'_rewrite_group',side_effect=rewrite):
            first=copy.run_copy_polish(job_dir=job,plugin=plugin,work_children=('B000000001',))
            test.assertFalse(first['failures']);test.assertEqual(1,len(calls))
            before=read_json(job/'reports/copy_v1.json');test.assertEqual({'B000000001'},set(before['child_map']))
            test.assertNotIn('__parent__',before['rows'])
            original=before['rows'][before['child_map']['B000000001']]
            second=copy.run_copy_polish(job_dir=job,plugin=plugin,work_children=('B000000002',))
            test.assertFalse(second['failures']);test.assertEqual(3,len(calls))
            after=read_json(job/'reports/copy_v1.json');test.assertEqual(2,len(after['child_map']))
            test.assertEqual(original,after['rows'][after['child_map']['B000000001']])
            from core.io import write_json
            raw=job/'source/apify_raw/US/B000000002.json';previous=raw.read_bytes()
            write_json(raw,{**read_json(raw),'title':'Changed source product'})
            test.assertFalse(copy.copy_artifact_current(job_dir=job,plugin=plugin))
            copy.run_copy_polish(job_dir=job,plugin=plugin,work_children=('B000000001',))
            current=read_json(job/'reports/copy_v1.json')
            test.assertEqual({'B000000001'},set(current['child_map']))
            test.assertNotIn('__parent__',current['rows'])
            raw.write_bytes(previous)
            copy.run_copy_polish(job_dir=job,plugin=plugin)
            test.assertTrue(copy.copy_artifact_current(job_dir=job,plugin=plugin))
            test.assertEqual(3,len(calls))


def verify_formal_family(test,*,with_lost_initial=False):
    """One formal run creates a real ZIP with pending copy, new required images and unrelated unknown POSTs."""
    from hashlib import sha256
    from contextlib import ExitStack
    from types import SimpleNamespace
    import json,time
    from tests.continuity_flow_fixture import fresh_family,form_images,gallery_services,raw_product
    from tests.role_restore_fixture import _candidate
    from tests.workspace_fixture import enroll_test_workspace
    from core import copy_polish as copy,publish,production
    from core.io import read_json,write_json
    from core.status import input_revision_id
    from core.batch_ledger import BatchLedger
    def bed_product(asin,asins):
        base=raw_product(asin,asins)
        color='White' if asin==asins[0] else 'Black'
        if 'variants' in base:base['variants']=[{'asin':a,'color':c} for a,c in zip(asins,('White','Black'))]
        if not with_lost_initial and asin==asins[-1]:base['images'] += [f'https://fixture.invalid/{asin}/{i}.png' for i in (6,9)]
        return {**base,'title':f'{color} Queen Wood Bed Frame',
            'bulletPoints':['Package includes 1 bed frame.','Headboard has an adjustable shelf.'],
            'description':'White queen wood bed frame with a headboard shelf.',
            'productDetails':{'Color':color,'Shape':'Rectangular','Assembly Instructions Description':'Assembly is required for this bed.', 'Size':'Queen','Material':'Wood','Model Number':'FX-001','Number of Items':'1',
                'Special Feature':'Headboard Shelf','Part Number':'FX-001','Finish Type':'Painted','Included Components':'Headboard',
                'Item Dimensions L x W x H':'83 x 60 x 36 inches','Item Weight':'88.0 lb',
                'Number of Doors':'2 doors' if asin==asins[0] else 'N/A'}}
    options={'category':'bed_frame','product':bed_product,'brand':'Safeplus','gtin_exempt':True}
    with fresh_family(count=2,**options) as (job,plugin,family),ExitStack() as stack:
        from core import api_registry, image_resources, search_terms
        # The fixture transport runs in this Python process and has no image subprocesses.
        stack.enter_context(patch.object(image_resources,'_rss',side_effect=lambda process:process.memory_info().rss))
        stack.enter_context(patch.object(image_resources,'_LEDGER',job.parent/'image-reservations.json'))
        stack.enter_context(patch.object(image_resources,'_system_memory_bytes',return_value=(32*1024**3,20*1024**3)))
        stack.enter_context(patch.object(search_terms,'default_search_term_db',return_value=job.parent/'fixture-search.sqlite'))
        # Both simulated workers use the same validated local providers throughout this order.
        read_entries=api_registry.load_registry_entries
        entries=read_entries()
        stack.enter_context(patch.object(api_registry,'load_registry_entries',
            new=lambda *,settings=None: entries if settings is None else read_entries(settings=settings)))
        stack.enter_context(patch.object(production,'_run_environment',side_effect=lambda req,stages:{'stages':stages}))
        stack.enter_context(patch.object(publish,'FACTORY_ROOT',job.parent))
        metadata=read_json(job/'job.json')
        business={'schema':'business-input-v2','maintenance':'operator_managed','source':'Synthetic seller declarations',
                  'scope':{k:metadata[k] for k in ('brand','marketplace','category_id','seller_id','seed_asin')},
                  'values':{'manufacturer':'Safeplus','country':'China','condition':'New','batteries_required':False,
                            'dangerous_goods':'Not Applicable','fulfillment':'Fulfillment by Merchant (Default)'},
                  'sku_values':{'FLOW-'+a:{'quantity':1,'is_fragile':False} for a in ('B000000001','B000000002')}}
        write_json(job/'job.json',{**metadata,**business['values'],'business_input':business})
        a,b='B000000001','B000000002'
        from tests import test_image_branch_v1 as gallery
        default_ocr=gallery.gallery_ocr
        stack.enter_context(patch.object(gallery,'gallery_ocr',side_effect=lambda i:(
            {**default_ocr(i),'lines':['Adjustable Shelf','Organize towels']} if i==9 else default_ocr(i))))
        tasks,prompts=form_images(job,plugin,family,work_children=(b,))
        promptmap={(p['child'],p['role']):p for p in prompts}
        posts=[];receipts={};objects={}
        def rewrite(**kw):
            return {'title':kw['source'].get('title') or 'Queen Wood Bed Frame',
                    'item_highlights':[] if kw['row_type']=='Parent' else ['Adjustable Headboard Shelf'],
                    'bullets':['Wood bed frame sized for a queen mattress','Headboard has an adjustable shelf'],
                    'description':'White queen wood bed frame with an adjustable headboard shelf.',
                    'provider':'synthetic','model':'synthetic','request_fingerprint':kw['expected_request_fingerprint']}
        stack.enter_context(patch.object(copy,'load_template_env',return_value={}))
        stack.enter_context(patch.object(copy,'_rewrite_group',side_effect=rewrite))
        metadata=read_json(job/'job.json');policy={'retention_mode':'operator_managed','verification_max_age_seconds':3600,'source':'Synthetic prior URL proof, not a real upload'}
        metadata['publication_policy']=policy;write_json(job/'job.json',metadata)
        ledger=BatchLedger(job.parent/'cached.sqlite');ledger.create(policy={'workers':1},source_revision='fixture')
        stack.enter_context(patch('core.production_batch.production_revision',return_value='fixture'))
        enroll_test_workspace(SimpleNamespace(enterContext=stack.enter_context),ledger)
        from core.production_batch import configuration_revision,_worker
        row=ledger.enqueue({'seed_asin':metadata['seed_asin'],'seller_id':'fixture','config_path':'','category':'bed_frame',
                            'config_semantics_sha256':configuration_revision('')},job)
        ledger.initialized(row['id']);worker=ledger.claim(ttl=180)
        import os,psutil
        pid=os.getpid()
        birth=psutil.Process(pid).create_time()
        ledger.attach_process(worker,pid,birth)
        system_birth=psutil.Process.create_time
        def process_birth(process,*args,**kwargs):
            if process.pid==pid:
                process._create_time=birth  # Retain psutil's normal PID-reuse identity for this fixture worker.
            return system_birth(process,*args,**kwargs)
        stack.enter_context(patch.object(psutil.Process,'create_time',process_birth))
        stack.enter_context(patch.dict('os.environ',{'FACTORY_BATCH_DB':str(ledger.path),'FACTORY_BATCH_JOB':row['id'],'FACTORY_BATCH_LEASE':worker['lease']}))
        from core.image_response import begin_response,submit_response,response_binding,response_directory,save_response,resolve_response
        from core.batch_ledger import admit_paid_request
        from core.service_response import start_submission
        from core.image_provider_routing import provider_order
        from tests.image_boundary_fixture import native_bytes
        from tests.audit_delivery_fixture import successful_get
        from core.io import file_sha256
        from core.production_batch import reconcile_operational_state,_settle
        from core.status import logical_task_id
        data=native_bytes((1600,1600))
        primary=provider_order(plugin)[0]
        def send(directory,provider,audit,*,unknown=False):
            path=begin_response(directory,provider=provider,audit=audit)
            audit.update(attempt_id=path.stem,client_request_id=path.stem,model='fixture',endpoint='https://fixture.invalid/v1/images/edits',receipt_path=str(path))
            admit_paid_request('image',path.stem,receipt_path=path,image_contract=input_revision_id([audit['response_binding'],provider]))
            submit_response(path,audit)
            posts.append((audit['logical_task_id'],provider))
            if not unknown:save_response(path,data,audit)
            return path
        extra=[t for t in tasks if t['child']==b and t['role'] in {'scene_02','func_02'}]
        test.assertEqual(0 if with_lost_initial else 2,len(extra),[(t['child'],t['role']) for t in tasks])
        for t in extra[:2]:
            p=promptmap[b,t['role']]
            rt={**t,'job_dir':str(job),'prompt':p['prompt'],'candidate_revision':0}
            audit={'response_binding':response_binding(rt),'request_id':input_revision_id(rt),'provider':primary,
                   'logical_task_id':t['logical_task_id'],'task_fingerprint':t['task_fingerprint'],
                   'references':[dict(kind=r['kind'],source_id=r['source_id'],sha256=file_sha256(job/r['path']),attachment_number=n)
                                 for n,r in enumerate(t['generation_references'],1)],
                   'inputs':[{'original_sha256':r['sha256'],'sent_sha256':r['sha256']} for r in t['generation_references']]}
            receipts[t['role']]=send(response_directory(rt),primary,audit,unknown=True)
        for t in tasks:
            if t['child']==b and t not in extra:_candidate(job,t,promptmap[b,t['role']])
        if not with_lost_initial:
            from core import final_source_intents as intents
            from core import image_role_ocr as ocr
            from core.io import read_jsonl,write_jsonl
            aux=next(t for t in tasks if t['child']==b and t['role']=='func_02')
            read={'source_id':aux['generation_references'][0]['source_id'],'box':[80,180,740,300],'rotation':0}
            path=job/'reports'/intents.FINAL_SOURCE_INTENT_ARTIFACT
            observed=read_jsonl(path)
            observed_row=next(s for s in observed if s['child']==b and s['source_sha256']==aux['source_sha256'])
            prior=observed_row['ocr_evidence']
            prior.update(model=ocr.PADDLEOCR_MODEL,job_id='full-labels',endpoint=ocr._DEFAULT_URL)
            _,full=ocr._transcription(job/ocr.PADDLEOCR_RECEIPTS,aux['source_sha256'],prior['endpoint'],prior.get('regions'))
            page={'width':1000,'height':1000,'parsing_res_list':[{'block_label':'text','block_content':prior['lines'][0],
                  'block_bbox':[120,180,450,250]}]}
            structured=[{'result':{'layoutParsingResults':[{'prunedResult':page}]}}]
            digest=sha256(json.dumps(structured,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
            write_json(full,{'key':full.stem,'job_id':prior['job_id'],'lines':prior['lines'],'source_sha256':aux['source_sha256'],
                             'structured_result':structured,'structured_sha256':digest})
            write_jsonl(path,observed)
            with patch.object(intents,'ocr_evidence_for_image',return_value={'available':False,'lines':[],
                       'endpoint':prior['endpoint'],'regions':[{'box':read['box'],'rotation':0}],
                       'model':ocr.PADDLEOCR_MODEL,'job_id':'optional-ocr','error':'Original OCR job is pending'}) as regional:
                intents.read_requested_source_text(job,plugin.category_id,b,'func_02',read,None,optional=True)
                waiting=next(s['ocr_evidence'] for s in read_jsonl(path) if s['child']==b and s['source_sha256']==aux['source_sha256'])
                test.assertEqual([{'text':prior['lines'][0],'box':[120,180,450,250]}],waiting.get('text_positions'))
                test.assertTrue(regional.call_args.kwargs['submit_only'])
                test.assertIn('optional-ocr',intents.read_requested_source_text(job,plugin.category_id,b,'func_02',read,None,optional=True))
                test.assertEqual(1,regional.call_count)
        from core.image_generation_executor import _finalize_local
        stack.enter_context(patch('core.image_generation.finalize_candidate',side_effect=_finalize_local))
        def transport(**kw):
            audit=kw['request_audit']
            audit['inputs']=[{'original_sha256':r['sha256'],'sent_sha256':r['sha256']} for r in audit['references']]
            return send(kw['response_directory'],kw['provider_name'],audit)
        def put(url,*,image_path,**kw):
            admit_paid_request('storage_put');start_submission()
            key=url.rsplit('/objects/',1)[-1];objects[key]=file_sha256(image_path)
            return SimpleNamespace(status_code=200,close=lambda:None)
        def get(url,**kw):
            start_submission()
            test.assertEqual(objects[url.rsplit('/objects/',1)[-1]],kw['expected_sha256'])
            return successful_get(url,**kw)
        stack.enter_context(patch('core.image_generation_executor.generate_with_provider_retries',side_effect=transport))
        stack.enter_context(patch.object(publish,'publish_upload_config',return_value=dict(provider='oci_par',endpoint='https://fixture.invalid/objects',public_base_url='https://fixture.invalid/objects')))
        stack.enter_context(patch.object(publish,'_preflight_upload_endpoint'))
        stack.enter_context(patch.object(publish,'_put_file_once',side_effect=put))
        stack.enter_context(patch.object(publish,'published_url_accessible',side_effect=get))
        original_replies={}
        def lose_reply(key,text):
            test.assertFalse(original_replies,'Duplicate initial planning POST')
            original_replies[key]=text
            raise TimeoutError('Lost response after the provider completed this original request')
        stack.enter_context(gallery_services(job,plugin,family,(a,),on_initial_send=lose_reply if with_lost_initial else None))
        request=production.JobRunRequest(job_dir=job,plugin=plugin,production=True,upload=True,write_excel=True,
            all_generation_tasks=True,execution_policy='progressive',resume=True)
        originals={role:file_sha256(path) for role,path in receipts.items()}
        test.assertFalse((job/'delivery/current.json').exists())
        if with_lost_initial:
            # Restart before writing the draft. No required task has formed for a.
            from threading import Event
            from core.planning_identity import journal_scope
            from core.planning_journal import PlanningJournal,journal_path
            from core.vision_gemini_client import request_key_for_planning
            from core.production_batch import _poll_source_receipts
            from core.delivery_package import archive_delivery
            original_runner=production._run_job_locked
            class ResidentStopped(BaseException):pass
            def stop_before_draft(req,stages):
                if req.template_mode=='draft' and list(stages)==['template']:raise ResidentStopped
                return original_runner(req,stages)
            with patch.object(production,'_run_job_locked',side_effect=stop_before_draft),test.assertRaises(ResidentStopped):
                production.run_job(request)
            ledger.record_execution(worker,1,finished=True);_settle(ledger,worker)
            original,=original_replies
            book=PlanningJournal(journal_path(job,a),child=a,scope_key=journal_scope(job,a),initialize=False)
            record=book.read()['requests'][original]
            test.assertEqual(('unknown',1),(record['status'],record['physical_count']))
            from core.final_source_intents import FINAL_SOURCE_INTENT_ARTIFACT, _local_measurements, _semantic_revision
            from core.io import read_jsonl, write_jsonl
            source_path=job/'reports'/FINAL_SOURCE_INTENT_ARTIFACT
            evidence=read_jsonl(source_path)
            source=next(r for r in evidence if r['child']==a and r['role']=='size')
            source['measurements'] += [{**_local_measurements(['12 in'])[0],'source_occurrence':'additional_visible_mark'}]
            source['input_revision_id']=_semantic_revision(source)
            write_jsonl(source_path,evidence)
            def poll():
                resident=BatchLedger(ledger.path)
                _poll_source_receipts(resident,resident.rows(),Event())
            poll();test.assertEqual([],ledger.revision_intents(row['id']))
            raw=json.dumps({'choices':[{'message':{'content':original_replies[original]},'finish_reason':'stop'}]}).encode()
            book.save_transport(original,job/record['context']['trace'],'body_received',dict(http_status=200,response_complete=True,
                response_bytes=len(raw),client_request_id=request_key_for_planning(original),provider=record['context'].get('provider') or 'synthetic',model='synthetic',
                protocol='openai',endpoint_path='/v1/chat/completions',max_output_tokens=8192),raw)
            n=len(posts);poll();intents=ledger.revision_intents(row['id'])
            test.assertEqual(1,len(intents),(ledger.rows()[0]['state'],ledger.rows()[0]['reason'],book.read()['requests'][original].get('recovery_issue')))
            intent,=intents
            test.assertEqual(('planning_receipt',a,original,[]),(intent['authority'],intent['child'],intent['request_id'],intent['roles']))
            owner=ledger.claim(key=row['id'],ttl=180)
            _worker(ledger.path,owner['id'],owner['lease']);_settle(ledger,owner);poll()
            test.assertEqual([],ledger.revision_intents(row['id']))
            test.assertEqual('delivered',ledger.rows()[0]['state'],ledger.rows()[0]['reason'])
            test.assertEqual('order_complete',archive_delivery(job)['context']['delivery']['completion'])
            test.assertCountEqual([logical_task_id('generate',child=a,role=role) for role in ('main','scene','func','size')],
                                  [owner for owner,_ in posts[n:]])
            test.assertEqual(1,book.read()['requests'][original]['physical_count'])
            _verify_archived_planning(test,job,ledger,row,a,b,posts)
            return
        result={}
        class FirstArchiveWritten(BaseException):pass
        run_stage=production._run_job_locked
        def interrupt_after_archive(req,stages):
            finished=run_stage(req,stages)
            if list(stages)==['template'] and finished.get('delivery_status')=='listing_ready':
                result.update(finished)
                raise FirstArchiveWritten
            return finished
        with patch.object(production,'_run_job_locked',side_effect=interrupt_after_archive),test.assertRaises(FirstArchiveWritten):
            production.run_job(request)
        for role,path in receipts.items():
            test.assertEqual(1,sum(owner==logical_task_id('generate',child=b,role=role) for owner,_ in posts))
            test.assertEqual(originals[role],file_sha256(path))
        from core.delivery_package import archive_delivery
        from io import BytesIO
        from zipfile import ZipFile
        from openpyxl import load_workbook
        test.assertEqual(('success','delivery_with_warnings','listing_ready'),
                         (result['workflow_status'],result['template_status'],result['delivery_status']),result.get('error'))
        plan=read_json(job/'template/plan.json')
        first_package=archive_delivery(job)
        with ZipFile(first_package['download_path']) as archive:
            test.assertEqual('delivery_with_warnings',json.loads(archive.read('template_plan.json'))['artifact_state'])
            exported=archive.read('listing.xlsm')
            old=json.loads(archive.read('release.json'))
        workbook_hash=sha256(exported).hexdigest()
        test.assertEqual(file_sha256(Path(plan['final_export_path'])),workbook_hash)
        workbook=load_workbook(BytesIO(exported),read_only=True)
        try:
            from core.template_engine import FIELD_ALIASES,analyze_template
            template=analyze_template(plan['template_path'])
            child_row=template.data_start_row+next(i for i,row in enumerate(plan['rows']) if row['row_type']=='Child')
            cells=next(workbook[template.sheet].iter_rows(min_row=child_row,max_row=child_row,values_only=True))
            def value(alias):return cells[template.fields[FIELD_ALIASES[alias][0]]-1]
            test.assertEqual('Rectangular',value('shape'))
            test.assertEqual('Yes',value('assembly_required'))
            test.assertEqual('No',value('is_fragile'))
            test.assertEqual('Queen (U.S. Standard)',value('size'))
            test.assertIsNone(value('model_name'))
        finally:
            workbook.close()
        ledger.record_execution(worker,0,finished=True)
        _settle(ledger,worker)
        test.assertEqual('delivered',ledger.rows()[0]['state'])
        test.assertFalse(ledger.alerts())
        from core.batch_console import status_snapshot,make_server,apply_action
        from tests.console_fixture import console_session
        legacy=ledger.enqueue({'purpose':'legacy_image_test','seed_asin':'B000000003','seller_id':'other'},job.parent/'archive-test')
        ledger.initialized(legacy['id'])
        ledger.record_alert(row['id'],'order_exception','Earlier incomplete required gallery')
        receipt_rel=next(iter(receipts.values())).relative_to(job).as_posix()
        ledger.record_alert(row['id'],'unknown_over_sla','Original request remains unresolved: '+receipt_rel)
        status=status_snapshot(ledger)
        test.assertEqual({'unknown_over_sla':False,'order_exception':True},{a['code']:a['historical'] for a in status['alerts']})
        view={v['id']:v for v in status['jobs']}
        test.assertTrue(view[legacy['id']]['history_only']);test.assertFalse(view[legacy['id']]['claimable'])
        info=view[row['id']];test.assertTrue(info['archive_available'])
        test.assertEqual({'done':8,'total':10,'required_done':8,'required_total':8,'optional_done':0,'optional_total':2,
                          'receipt_waiting':2,'optional_waiting':2,'actionable':0,'source_count':10,
                          'source_covered':8,'source_started':10,'source_submitted':8,'source_unresolved':2,'unformed':0,'reference_only':0,'planned_total':10,
                          'source_coverage_basis':'sent_attachments','historical_coverage':None,'delivered_revision_waits':[]},info['images'])
        from core.batch_console import image_progress
        for s in old['source_inventory_coverage']['rows']:s.pop('sent_attachments',None)
        old['source_inventory_coverage']['covered_count']=10
        checked=image_progress(old,job)
        test.assertEqual((8,10,'archived_receipts'),(checked['source_covered'],checked['historical_coverage'],checked['source_coverage_basis']))
        test.assertIsNone(image_progress(old)['source_covered'])
        with make_server(ledger.path,port=0) as server,console_session(server) as session:
            url=f'http://127.0.0.1:{server.server_port}'+info['workbook_download']
            downloaded=session.get(url)
            test.assertEqual(200,downloaded.status_code)
            test.assertEqual(workbook_hash,sha256(downloaded.content).hexdigest())
        roles=list(receipts)
        def wake():
            n=len(ledger.revision_intents(row['id']))
            reconcile_operational_state(ledger,job_ids=(row['id'],))
            return len(ledger.revision_intents(row['id']))-n
        # No new receipt means that neither unknown slot is claimable, even after a restart.
        facts=job/'source/product_family_v3.json';facts.write_bytes(facts.read_bytes()+b'\n')
        test.assertEqual(0,wake())
        test.assertIsNone(ledger.claim(key=row['id'],ttl=180))
        objects_before=dict(objects)
        before=len(posts)
        for index,role in enumerate(roles):
            receipt=receipts[role]
            if index==0:
                receipt.with_suffix('.bin').write_bytes(data)
                broken=job/'reports/copy_requests/unrelated.json'
                broken.parent.mkdir(exist_ok=True);broken.write_text('{',encoding='utf-8')
                test.assertEqual(1,wake())
                test.assertTrue(any(alert['code']=='unreadable_receipt' for alert in ledger.alerts()))
            else:
                proof={'status':'failed','output_available':False,'request_id':receipt.stem,'provider':primary,'source_reference':'fixture provider transaction'}
                body={'id':row['id'],'decision_id':'console-proof-recovery','action':'resolve_image','resolution':'provider_confirmed_failure',
                      'receipt':receipt.relative_to(job).as_posix(),'receipt_sha256':originals[role],'provider_record':proof,'reason':'Imported provider transaction'}
                ledger.begin_action(row['id'],body['decision_id'],body)
                resolve_response(job,str(receipt),action=body['resolution'],reason=body['reason'],provider_record=proof)
                # The owning stage committed its evidence before the console process settled its decision.
                recovered=apply_action(ledger,body)
                test.assertEqual(('original_owner',True),(recovered.get('recovered_from'),recovered.get('queued')),recovered)
            queued=ledger.revision_intents(row['id'])
            test.assertEqual(roles[:index+1],[i['role'] for i in queued])
            test.assertEqual(['recover_local','switch_provider'][:index+1],[i['action'] for i in queued])
            test.assertEqual(before,len(posts))
        resume=ledger.claim(key=row['id'],ttl=180);test.assertIsNotNone(resume)
        def new_put(addr,**kw):
            test.assertNotIn(addr.rsplit('/objects/',1)[-1],objects_before)
            return put(addr,**kw)
        with patch.object(publish,'_put_file_once',side_effect=new_put):
            _worker(ledger.path,resume['id'],resume['lease'])
        _settle(ledger,resume)
        test.assertEqual(['completed']*2,[i['outcome'] for i in ledger.revision_intents(row['id'],lease=resume['lease'])])
        test.assertEqual(before+1,len(posts));test.assertEqual(logical_task_id('generate',child=b,role=roles[1]),posts[-1][0])
        test.assertNotEqual(primary,posts[-1][1]);test.assertEqual(originals[roles[1]],file_sha256(receipts[roles[1]]))
        test.assertEqual(0,wake())
        from core.release_manifest import RELEASE_ARTIFACT,build_release_manifest
        settled=read_json(job/'reports'/RELEASE_ARTIFACT)
        test.assertEqual('order_complete',archive_delivery(job)['context']['delivery']['completion'],
            (settled['production_task_completion'],[(s['source_id'],s['status'],s.get('blocking_reason')) for s in
             settled['source_inventory_coverage']['rows'] if s['status']!='covered']))
        target=next(slot for slot in settled['rows'] if slot['child']==a and slot['role']=='size')
        original=job/target['local_path'];withheld=original.with_name(original.name+'.withheld')
        original.rename(withheld)
        try:
            partial=build_release_manifest(job_dir=job,plugin=plugin,read_only=True)
            gaps=[(s['child'],s['role']) for s in partial['rows'] if s['required_slot'] and s['final_decision']!='approved']
            test.assertEqual([(a,'size')],gaps)
            test.assertNotEqual('success',partial['image_listing_readiness'])
            test.assertTrue(Path(first_package['download_path']).is_file())
        finally:
            withheld.rename(original)


def _verify_archived_planning(test,job,ledger,row,a,b,posts):
    # A restarted resident receives one late original while a different slot still has no answer.
    from threading import Event
    from core.planning_identity import journal_scope
    from core.planning_journal import PlanningJournal,journal_path
    from core.vision_gemini_client import request_key_for_planning
    from core.production_batch import _poll_source_receipts,review_revision,_worker,_settle
    from core.delivery_package import archive_delivery
    from core.batch_ledger import BatchLedger
    import json
    pending=[]
    for child,role in ((a,'size'),(b,'scene')):
        book=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child))
        trace=book.path.parent/('fixture-late-'+role);trace.mkdir()
        (trace/'request.txt').write_text('retained original planning request')
        key=book.reserve('tool_calls',context={'roles':[role],'provider':'fixture','trace':trace.relative_to(job).as_posix()})
        book.physical(key,1);book.settle(key);pending.append((book,key,trace))
    def poll():
        resident=BatchLedger(ledger.path)
        _poll_source_receipts(resident,[r for r in resident.rows() if r['id']==row['id']],Event())
    before=len(posts);admitted=ledger.cost()['admitted_requests']
    poll();test.assertEqual([],ledger.revision_intents(row['id']))
    book,key,trace=pending[0];raw=b'{"choices":[{"message":{"content":"{}"}}]}'
    old_revision=review_revision(job,ledger=ledger)
    book.save_transport(key,trace,'body_received',{'http_status':200,'response_complete':True,'response_bytes':len(raw),
        'client_request_id':request_key_for_planning(key),'provider':'fixture','model':'fixture','protocol':'openai',
        'endpoint_path':'/v1/chat/completions','elapsed_ms':1,'max_output_tokens':500},raw)
    test.assertEqual(old_revision,review_revision(job,ledger=ledger))
    poll();intent,=ledger.revision_intents(row['id'])
    test.assertEqual(('planning_receipt',a,['size'],key),(intent['authority'],intent['child'],intent['roles'],intent['request_id']))
    from core.production import JobRunRequest
    from core.production_batch import _execute_revision
    from core.plugin import load_plugin
    req=JobRunRequest(job_dir=job,plugin=load_plugin(json.loads(row['spec'])['category']),production=False)
    with patch('core.production.run_job',side_effect=AssertionError('Already delivered size must not enter planning')):
        test.assertEqual('',_execute_revision(ledger,{**row,'package':None},req,intent))
    owner=ledger.claim(key=row['id'],ttl=180)
    _worker(ledger.path,owner['id'],owner['lease']);_settle(ledger,owner);poll()
    test.assertEqual([],ledger.revision_intents(row['id']))
    test.assertEqual(('delivered','completed'),(ledger.rows()[0]['state'],ledger.revision_intents(row['id'],lease=owner['lease'])[0]['outcome']))
    sibling,original_key,_=pending[1]
    test.assertEqual(('unknown',1),(sibling.read()['requests'][original_key]['status'],sibling.read()['requests'][original_key]['physical_count']))
    test.assertEqual((before,admitted),(len(posts),ledger.cost()['admitted_requests']))
    test.assertEqual('order_complete',archive_delivery(job)['context']['delivery']['completion'])
    from core.batch_console import apply_action, evidence
    ledger.pause(True)
    retry = dict(action='planning_retry', id=row['id'], decision_id='scoped-original-plan-retry',
                 expected_snapshot=evidence(ledger,row['id'])['snapshot'], acknowledge_risk=True,
                 child=b, request_id=original_key, allow_same_provider=True, reason='Retry only the frozen scene')
    test.assertEqual('applied',apply_action(ledger,retry)['status'])
    test.assertEqual('applied',apply_action(ledger,retry)['status'])
    intent, = BatchLedger(ledger.path).revision_intents(row['id'])
    test.assertEqual((b,['scene'],original_key), (intent['child'],intent['roles'],intent['request_id']))
    test.assertEqual(sibling.read()['requests'][original_key]['resolution']['authorization_id'],intent['authorization_id'])
    test.assertIsNone(ledger.claim(key=row['id'],ttl=180))
    test.assertEqual(admitted,ledger.cost()['admitted_requests'])
    from contextlib import redirect_stdout
    from io import StringIO
    from scripts import factory
    queued = ledger.rows()[0]
    for action in ('recover_received','close_unknown'):
        argv = ['factory','resolve-planning-response','--job',str(job),'--child',b,
                '--request-id',original_key,'--action',action,'--decision-id','cli-'+action,
                '--reason','Process only this original planning receipt']
        with patch('sys.argv',argv), patch('core.batch_ledger.workspace_ledger_path',return_value=ledger.path), redirect_stdout(StringIO()) as output:
            test.assertEqual(0,factory.main(),output.getvalue())
        current = ledger.rows()[0]
        test.assertEqual((queued['state'],queued['reason'],queued['attempt']),(current['state'],current['reason'],current['attempt']))
        test.assertEqual([intent],ledger.revision_intents(row['id']))
    closed = sibling.read()['requests'][original_key]
    test.assertEqual(('closed','unknown',1),(closed['status'],closed['resolution']['original_outcome'],closed['physical_count']))
