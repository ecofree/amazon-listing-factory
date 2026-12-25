"""Reproduce a late OCR result using the normal source and recovery entries."""
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
import json


def verify_corrected_gallery_slot(test, job, kit):
    from copy import deepcopy
    from shutil import copy2
    from tempfile import TemporaryDirectory
    from core.final_source_intents import _local_measurements
    from core.image_response import begin_response, submit_response, save_response, finish_response
    from core.image_task_inputs import initial_output_inventory
    from core.io import file_sha256
    from core.planning_journal import journal_path
    from tests.image_boundary_fixture import native_bytes

    sources=deepcopy(kit['source_references'])
    diagram=next(s for s in sources if s['source_id']=='source_05')
    diagram.update(role='size',claims=[],measurements=_local_measurements(['6 ft','5 in','6 in']))
    diagram['observation']['reference_purposes']=['measurement']
    partial={**diagram,'source_id':'source_11','source_sha256':'f'*64,
             'measurements':[{**m,'source_label':'Headboard height'} for m in diagram['measurements'][:1]]}
    test.assertEqual([{'role':'size','source_id':'source_11'}],initial_output_inventory([partial],requested_roles=['size']))
    table = _local_measurements(['Holds no box spring needed | 600 lbs', 'Shipping weight | 70 lbs',
                                 'Supports 3 shelves | 500 lbs'], diagram=True)
    test.assertEqual([('600 lb','capacity')], [(m['text'],m['measurement_kind']) for m in table])
    test.assertEqual([('188 cm','length'),('74 in','length')], [(m['text'],m['axis_hint']) for m in
                     _local_measurements([r'Length\n188 cm | 74"'],diagram=True)])
    detail={**diagram,'role':'func','source_id':'source_10','source_sha256':'d'*64,'source_index':10,
            'measurements':_local_measurements(['Under-bed clearance 11.2 in'])}
    original={'output_inventory':[{'role':'size','source_id':detail['source_id']}], 'source_references':[detail]}
    def sizes(rows):return {r['role']:r['source_id'] for r in rows if r['role'].startswith('size') and r['source_id']}
    mixed={**detail,'measurements':_local_measurements(['4 FT / 48 IN','24 IN WIDE','6 IN TALL','6.5 IN WIDE'])}
    test.assertEqual([('24 in','width'),('6 in','height'),('6.5 in','width')],[(m['text'],m['axis_hint']) for m in mixed['measurements'] if m['axis_hint']])
    previous_slots={'source_references':[mixed],'output_inventory':[{'role':'func','source_id':mixed['source_id']},{'role':'size','source_id':''}]}
    for previous in (None,previous_slots):
        slots=initial_output_inventory([mixed],previous=previous)
        test.assertEqual({'size','func'},{i['role'] for i in slots if i['source_id']==mixed['source_id'] and i['role'] in {'size','func'}})
    test.assertEqual({'size':diagram['source_id']},sizes(initial_output_inventory([mixed,diagram])))
    test.assertEqual({'size':detail['source_id'],'size_02':diagram['source_id']},
                     sizes(initial_output_inventory([detail,diagram],previous=original)))
    with TemporaryDirectory() as tmp:
        real=Path(tmp)
        journal=journal_path(real,kit['child'])
        journal.parent.mkdir(parents=True)
        copy2(journal_path(job,kit['child']),journal)
        def bindings(**kwargs):
            return {s['role']:s['source_id'] for s in initial_output_inventory(sources,previous=kit,job=real,**kwargs)}
        binding='1'*64
        audit={'logical_task_id':f"generate:{kit['child']}:func_02",'response_binding':binding}
        receipt=begin_response(real/'reports/image_responses'/binding,provider='fixture',audit=audit)
        submit_response(receipt,audit)
        test.assertEqual('source_05',bindings()['func_02'])
        test.assertEqual('source_05',bindings()['size_02'])
        save_response(receipt,native_bytes((1024,1024)),audit)
        finish_response(receipt,'finalized')
        before=file_sha256(receipt)
        unrelated=receipt.parent.parent/('2'*64)/'old.json'
        unrelated.parent.mkdir()
        unrelated.write_text('{',encoding='utf-8')
        test.assertEqual('source_05',bindings()['func_02'])
        test.assertEqual({'func_02':'source_05'},bindings(requested_roles=['func_02']))
        unassigned={'role':'func_09','source_id':''}
        waiting={**kit,'output_inventory':[unassigned]}
        test.assertEqual([unassigned],initial_output_inventory(sources,previous=waiting,job=real,requested_roles=['func_09']))
        kept=[{'role':'size_02','source_id':'source_05'}]
        test.assertEqual(kept,initial_output_inventory(sources,previous={**kit,'output_inventory':kept},
            job=real,requested_roles=['func_02','size_02']))
        test.assertEqual({'func_02':'source_05','size_02':'source_05'},bindings(requested_roles=['func_02','size_02']))
        placeholder={**kit,'output_inventory':[{'role':'func_02','source_id':''}]}
        test.assertEqual(placeholder['output_inventory'],initial_output_inventory(sources,previous=placeholder,job=real,
                         requested_roles=['func_02']))
        test.assertEqual(before,file_sha256(receipt))
        test.assertEqual('source_05',bindings(requested_counts={'func':2})['func_02'])
        # The same evidence can correct the original allocation before any image is issued.
        real=Path(tmp)/'unissued'
        journal=journal_path(real,kit['child'])
        journal.parent.mkdir(parents=True)
        copy2(journal_path(job,kit['child']),journal)
        test.assertNotEqual('source_05',bindings(requested_counts={'func':2})['func_02'])
        diagram['observation']['reference_purposes'].append('feature')
        diagram['claims']=[{'text':'$ Dims 19 | 23 / 4'}]
        test.assertNotIn('func_02',bindings())
        diagram['claims']=[{'text':'Adjustable shelf'}]
        test.assertEqual('source_05',bindings()['func_02'])


def verify_late_ocr(test, job, plugin, response, result):
    import os
    from core import image_role_ocr as ocr
    from core.final_source_intents import build_final_source_intents, reconcile_ocr_results, read_final_source_intents
    from core.io import read_json
    from core.status import input_revision_id

    times={};sim=[1000.0];gets=[];posts=[];arrivals={}
    clock=SimpleNamespace(time=lambda:sim[0],monotonic=lambda:sim[0],
                          sleep=lambda seconds:sim.__setitem__(0,sim[0]+seconds))
    def post(_url,*,files,**kw):
        index=int(Path(files['file'][0]).stem.rsplit('_',1)[1]);key=f'late-{index}'
        times[key]=sim[0];posts.append(key)
        return response({'data':{'jobId':key}})
    def status(url,**kw):
        key=url.rsplit('/',1)[1];gets.append(key)
        delay={'late-2':66,'late-3':675}.get(key,0)
        state='done' if sim[0]-times[key]>=delay else 'running'
        return response({'data':{'jobId':key,'state':state,'resultUrl':{'jsonUrl':'https://fixture.invalid/'+key+'.jsonl'}}})
    def schedule(child,role,index,sha,original,revision):
        arrivals[input_revision_id([child,role,index,sha,original,revision])]=(child,role)
    with patch.dict(os.environ,{'PADDLEOCR_API_URL':'https://fixture.invalid/late','PADDLEOCR_TIMEOUT':'60',
                                'PADDLEOCR_POLL_INTERVAL':'10','PADDLEOCR_API_TOKEN':'fixture'}), patch.object(
            ocr,'time',clock),patch.object(ocr.requests,'post',side_effect=post),patch.object(
            ocr.requests,'get',side_effect=status),patch.object(ocr,'request_public_url',side_effect=result):
        rows=build_final_source_intents(job_dir=job,plugin=plugin,workers=1)['tasks']
        test.assertTrue(all(not rows[i]['ocr_evidence']['available'] for i in (2,3)))
        before=list(posts);n=len(gets)
        reconcile_ocr_results(job,plugin,queue=schedule,settings=os.environ,active=lambda:False)
        test.assertEqual(n,len(gets))
        sim[0]=max(times['late-2']+66,sim[0])
        # Before the initial plan a due read may have finished remotely while a
        # sibling was classified. Restore only the intent artifact for the next scenario.
        from core.final_source_intents import FINAL_SOURCE_INTENT_ARTIFACT
        artifact=job/'reports'/FINAL_SOURCE_INTENT_ARTIFACT
        snapshot=artifact.read_bytes()
        def local():
            r=rows[2]
            reconcile_ocr_results(job,plugin,queue=None,settings=os.environ,before_plan=(r['child'],),
                local_sources={(r['child'],r['source_index'],r['source_sha256'])})
        local()
        test.assertEqual((before,n),(posts,len(gets)))
        reconcile_ocr_results(job,plugin,queue=None,settings=os.environ,before_plan=(rows[2]['child'],))
        test.assertEqual(['late-2'],[k for k in gets[n:] if k=='late-2'])
        test.assertEqual(before,posts)
        test.assertEqual('func',read_final_source_intents(job,plugin=plugin)[2]['role'])
        artifact.write_bytes(snapshot)
        sim[0]+=11
        n=len(gets)
        # The sealed order has no prior wake. Retrieve only the original GET,
        # without changing the first-pass roles or dispatching another task.
        import json
        from threading import Event
        from core.production_batch import _poll_source_receipts
        posted=rows[2]
        settled_order=dict(id='freeze',path=str(job),state='completed',
                           spec=json.dumps(dict(purpose='image_test',category=plugin.category_id)))
        empty=SimpleNamespace(settings=lambda:{'paused':False},revision_intents=lambda key:[],
                              record_alert=lambda *args:test.fail(str(args)))
        with patch('core.io.environment_values',return_value=os.environ),patch('core.plugin.load_plugin',return_value=plugin):
            _poll_source_receipts(empty,[settled_order],Event(),first_pass=True)
        test.assertEqual(before,posts)
        test.assertGreater(len(gets),n)
        network_counts=(len(posts),len(gets))
        local();local()
        test.assertEqual('func',read_final_source_intents(job,plugin=plugin)[2]['role'])
        test.assertEqual(network_counts,(len(posts),len(gets)))
        artifact.write_bytes(snapshot)
        # Interrupt the first consumer after it has saved the full result and
        # before acknowledging its queued work. A new consumer starts only with disk state.
        with test.assertRaisesRegex(RuntimeError,'restart'):
            reconcile_ocr_results(job,plugin,queue=lambda *args: (_ for _ in ()).throw(RuntimeError('restart')),settings=os.environ)
        sim[0]=max(times['late-3']+675,sim[0])
        reconcile_ocr_results(job,plugin,queue=schedule,settings=os.environ)
        reconcile_ocr_results(job,plugin,queue=schedule,settings=os.environ)
        settled=read_final_source_intents(job,plugin=plugin)
        test.assertEqual(['func','size'],[settled[i]['role'] for i in (2,3)])
        from core.production_batch import _execute_ocr_revisions
        source=settled[2];child=source['child']
        identity=(source['source_index'],source['source_sha256'],source['input_revision_id'])
        intent=dict(child=child,source_index=identity[0],source_sha256=identity[1],source_revision=identity[2],
                    ocr_job_id=source['ocr_evidence']['job_id'],role='func_02',decision_id='late')
        from core.production import JobRunRequest
        req=JobRunRequest(job,plugin)
        old=dict(child=child,role='func_03',source_sha256='other',final_decision='blocked_task')
        size=dict(child=child,role='size',source_sha256=identity[1],final_decision='approved')
        release={'rows':[old,size],'source_inventory_coverage':{'rows':[{**intent,'allocated_roles':['size']}]}}
        with patch('core.production_batch._current_ocr_inventory',return_value={identity:({'size':identity[1],'func_03':identity[1]}, {})}), \
             patch('core.release_manifest.build_release_manifest',return_value=release), \
             patch('core.production_batch._delivered_slot_proofs',return_value={(child,'size'):'ok'}), \
             patch('core.production_batch.read_json',return_value={}), \
             patch('core.production.run_job',return_value={}) as issue:
            old['request_outcome']='unknown'
            test.assertTrue(_execute_ocr_revisions(req,[intent],queue=None)['late'])
            issue.assert_not_called()
            del old['request_outcome']
            test.assertTrue(_execute_ocr_revisions(req,[intent],queue=None)['late'])
            test.assertEqual(('func_03',),issue.call_args.args[0].work_roles)
            # A corrected edit can be dispatched even while a sibling using the same source waits.
            from core.production_batch import _ocr_targets, _ocr_delivery
            linked=_ocr_targets(intent,{identity:({'func_03':identity[1]},{'func':'new-anchor'})})
            test.assertEqual({'func_03':identity[1],'func':'new-anchor'},linked)
            test.assertEqual(['func'],_ocr_delivery(intent,{(child,'func'):{'source_sha256':'new-anchor'}},
                                                     {(child,'func'):'ok'},linked))
            test.assertFalse(_ocr_delivery(intent,{(child,'func'):old},{(child,'func'):'ok'},linked))
            # A late first plan must also form the child's main and size tasks.
            release['rows']=[]
            test.assertTrue(_execute_ocr_revisions(req,[intent],queue=None)['late'])
            test.assertEqual((child,),issue.call_args.args[0].work_children)
            test.assertFalse(issue.call_args.args[0].work_roles)
        test.assertEqual(['6 ft','5 in','6 in'], [m['text'] for m in settled[3]['measurements']])
        test.assertEqual([], settled[3]['claims'])
        test.assertNotIn('feature', settled[3]['visual_evidence']['reference_purposes'])
        test.assertIn('6 $ _ft $', settled[3]['ocr_evidence']['lines'])
        test.assertEqual({'func','size'},{v[1] for v in arrivals.values()})
        test.assertEqual(2,len(arrivals));test.assertEqual(before,posts)
        for index in (2,3):
            row=settled[index]
            _,path=ocr._transcription(job/ocr.PADDLEOCR_RECEIPTS,row['source_sha256'],
                                      os.environ['PADDLEOCR_API_URL'],row['ocr_evidence'].get('regions'))
            saved=read_json(path)
            test.assertEqual(row['source_sha256'],saved['source_sha256'])
            test.assertIn('prunedResult',saved['structured_result'][0]['result']['layoutParsingResults'][0])
        from core.final_source_intents import SourceRoleReviewPending, record_source_intent_review
        record_source_intent_review(job,child=child,source_index=1,role='scene',reason='Reviewed furnished room')
        with test.assertRaises(SourceRoleReviewPending):read_final_source_intents(job,plugin=plugin,children={child})
        with patch('core.final_source_intents.ocr_evidence_for_image',side_effect=AssertionError('Local review sent a request')):
            current=build_final_source_intents(job_dir=job,plugin=plugin,work_children=(child,),allow_ocr_submit=False)['tasks']
        test.assertEqual('scene',current[1]['role'])
        test.assertEqual(settled[3]['measurements'],current[3]['measurements'])
        from core.final_source_intents import _prepare_source
        from core.io import file_sha256
        from tests.test_image_branch_v1 import _child
        fixture=Path(__file__).parent/'fixtures'/'canopy_frame_dimension.jpg'
        chart=job/'images'/'canopy-dimensions.jpg';chart.write_bytes(fixture.read_bytes())
        downloaded={'child':child,'index':1,'source_sha256':file_sha256(chart),'raw_path':str(chart.relative_to(job))}
        transcription={'available':True,'job_id':'stored-chart','lines':[r'$$ \begin{array}{r}77.56 \\ 11.2\end{array} $$','Weight Capacity']}
        checked=_prepare_source(job,plugin,downloaded,_child(),None,job/ocr.PADDLEOCR_RECEIPTS,None,
                                transcription=transcription,allow_submit=False)
        test.assertEqual('size',checked['role'])
        chart.write_bytes(fixture.with_name('tall_cabinet_dimension.jpg').read_bytes())
        ruled=_prepare_source(job,plugin,{**downloaded,'source_sha256':file_sha256(chart)},_child(),None,
                              job/ocr.PADDLEOCR_RECEIPTS,None,transcription={'available':True,'job_id':'ruler','lines':[]},allow_submit=False)
        test.assertEqual('size',ruled['role'])
        abbreviated=_prepare_source(job,plugin,{**downloaded,'source_sha256':file_sha256(chart)},_child(),None,
                                    job/ocr.PADDLEOCR_RECEIPTS,None,transcription={'available':True,'job_id':'heading','lines':['Overall Dims:','Cabinet details']},allow_submit=False)
        test.assertEqual('size',abbreviated['role'])
        cabinet=fixture.with_name('open_cabinet_appearance.jpg')
        chart.write_bytes(cabinet.read_bytes())
        alternate=_prepare_source(job,plugin,{**downloaded,'source_sha256':file_sha256(chart)},_child(),None,
                                  job/ocr.PADDLEOCR_RECEIPTS,None,
                                  transcription={'available':True,'job_id':'stored-alternate','lines':['🌴','C','O']},allow_submit=False)
        test.assertEqual('reference_only',alternate['role'])
        chart.write_bytes(fixture.with_name('cabinet_maker_attribution.jpg').read_bytes())
        for height,expected in [('7ft','func'),('6ft','review_required')]:
            photo=_prepare_source(job,plugin,{**downloaded,'source_sha256':file_sha256(chart)},
                {**_child(),'title':height+' Tall Storage Cabinet'},None,job/ocr.PADDLEOCR_RECEIPTS,None,
                transcription={'available':True,'job_id':'merged','lines':['7ft Amazing Height Perfect Housewarming Gift']},
                allow_submit=False)
            test.assertEqual(expected,photo['role'])
            test.assertFalse(photo['feature_lines'])
            if expected=='func':test.assertEqual(['7 ft'],[v['text'] for v in photo['measurements']])
        from core.image_task_inputs import initial_output_inventory
        from tests.test_visual_flow_contract import source
        diagram={**source(),'role':checked['role'],'source_id':'source_01','source_index':1,
                 'claims':[{'text':'Weight Capacity'}]}
        diagram['observation']['reference_purposes']=['measurement']
        prior={'output_inventory':[{'role':role,'source_id':'source_01'} for role in ('size','func_03')]}
        test.assertEqual(['size'],[s['role'] for s in initial_output_inventory([diagram],previous=prior)])
        vacant={'output_inventory':[{'role':'size','source_id':''},{'role':'size_02','source_id':'source_01'}]}
        test.assertEqual([{'role':'size','source_id':'source_01'},vacant['output_inventory'][1]],
                         initial_output_inventory([diagram],previous=vacant))
        diagram['claims'].append({'text':'Adjustable upper shelf'})
        test.assertEqual(['size','func_03'],[s['role'] for s in initial_output_inventory([diagram],previous=prior)])
        row=settled[2]
        original=row['ocr_evidence']
        test.assertFalse(original.get('regions'))
        mixed={**original,'available':False,'regions':[{'box':[0,0,500,500],'rotation':0}]}
        recovered=ocr.ocr_evidence_for_image(job/row['source_path'],receipt_root=job/ocr.PADDLEOCR_RECEIPTS,original=mixed)
        test.assertEqual((original['job_id'],original['lines']),(recovered['job_id'],recovered['lines']))
        test.assertFalse(recovered.get('regions'))
        claimed={**mixed,'read_method':'original-crops-v1'}
        invalid=ocr.ocr_evidence_for_image(job/row['source_path'],receipt_root=job/ocr.PADDLEOCR_RECEIPTS,original=claimed)
        test.assertFalse(invalid['available'])
        test.assertEqual(before,posts)
        test.assertEqual(before,posts)
        old=settled[4]['ocr_evidence'];path=job/settled[4]['source_path'];root=job/ocr.PADDLEOCR_RECEIPTS
        new={**os.environ,'PADDLEOCR_API_URL':'https://fixture.invalid/replacement'}
        sim[0]+=600
        blocked=ocr.ocr_evidence_for_image(path,receipt_root=root,original=old,settings=new,replace_failed=True)
        test.assertEqual(old['job_id'],blocked['job_id']);test.assertEqual(before,posts)
        missing=response({});missing.status_code=404;missing.headers['Retry-After']='200'
        with patch.object(ocr.requests,'get',return_value=missing) as lookup:
            for _ in range(2):ocr.ocr_evidence_for_image(path,receipt_root=root,original=old)
            test.assertEqual(1,lookup.call_count);test.assertEqual(before,posts)
        sim[0]+=201
        with patch.object(ocr.requests,'get',return_value=response({'data':{'state':'failed'}})):
            failure=ocr.ocr_evidence_for_image(path,receipt_root=root,original=old)
        test.assertTrue(failure['terminal']);test.assertEqual(before,posts)
        body={'result':{'layoutParsingResults':[{'prunedResult':{'parsing_res_list':[{'block_content':'Storage shelf'}]}}]}}
        with patch.object(ocr.requests,'post',return_value=response({'data':{'jobId':'replacement-4'}})) as retry,patch.object(
                ocr.requests,'get',return_value=response({'data':{'state':'done','resultUrl':{'jsonUrl':'https://fixture.invalid/result'}}})),patch.object(
                ocr,'request_public_url',return_value=response(body)):
            for _ in range(2):
                restored=ocr.ocr_evidence_for_image(path,receipt_root=root,original=failure,settings=new,replace_failed=True)
                test.assertEqual('replacement-4',restored['job_id'])
                test.assertEqual(['Storage shelf'],restored['lines'])
            test.assertEqual(1,retry.call_count)
        refused=response({'code':10010,'msg':'Task submission queue is full'})
        route={**os.environ,'PADDLEOCR_API_URL':'https://fixture.invalid/queue'}
        with patch('core.model_call_health.model_call_health_ledger_path',return_value=job/'ocr-health.json'),patch.object(ocr.requests,'post',return_value=refused) as submit:
            rejected=ocr.ocr_evidence_for_image(path,receipt_root=root,settings=route)
            replayed=ocr.ocr_evidence_for_image(path,receipt_root=root,settings=route)
            test.assertFalse(rejected.get('job_id'))
            test.assertEqual(rejected['next_read'],replayed['next_read'])
            other_source=ocr.ocr_evidence_for_image(job/settled[3]['source_path'],receipt_root=root,settings=route)
            test.assertEqual('Waiting for PaddleOCR submission queue',other_source['error'])
            test.assertEqual(1,submit.call_count)
            from tempfile import TemporaryDirectory
            from threading import Event
            from core.io import write_json,write_jsonl
            from core.batch_ledger import BatchLedger
            from core.production_batch import _poll_source_receipts,_execute_ocr_revisions
            from core.final_source_intents import FINAL_SOURCE_INTENT_ARTIFACT
            with TemporaryDirectory() as case:
                folder=Path(case); ledger=BatchLedger(folder/'queue.sqlite')
                ledger.create(policy={'max_attempts':1},source_revision='fixture')
                seed='B000000001'
                spec=dict(purpose='image_test',seed_asin=seed,child_ids=[seed],category='bed_frame',seller_id='fixture',freeze_id='retry')
                key=ledger.enqueue(spec,folder)['id'];ledger.initialized(key)
                lease=ledger.claim(ttl=60,keys=(key,));ledger.complete(lease,state='exception',reason='Original OCR rejected')
                (folder/'reports/paddleocr_vl/requests').mkdir(parents=True)
                write_jsonl(folder/'reports'/FINAL_SOURCE_INTENT_ARTIFACT,[dict(child=seed,source_index=1,
                    source_sha256=row['source_sha256'],ocr_evidence=rejected)])
                with patch('core.final_source_intents.reconcile_ocr_results'),patch.object(ocr,'next_original_ocr_poll',return_value=(None,False)):
                    idle=ledger.rows()
                    with patch('core.production_batch.time',SimpleNamespace(time=lambda:rejected['next_read']['at']-1)):
                        _poll_source_receipts(ledger,idle,Event())
                    test.assertEqual([],ledger.revision_intents(key))
                    with patch('core.production_batch.time',SimpleNamespace(time=lambda:rejected['next_read']['at']+1)):
                        for _ in range(2):_poll_source_receipts(ledger,idle,Event())
                intents=BatchLedger(ledger.path).revision_intents(key)
                test.assertEqual([(seed,'source_01','read_source',rejected['next_read'])],
                    [(i['child'],i['role'],i['action'],i['next_read']) for i in intents])
                test.assertTrue(intents[0]['reason']);test.assertEqual(1,submit.call_count)
                write_json(folder/'job.json',{})
                from functools import partial
                from core.production_batch import _queue_settled_source
                lease=ledger.claim(ttl=60,keys=(key,))
                enqueue=partial(_queue_settled_source,ledger,key,worker_lease=lease['lease'])
                with patch('core.final_source_intents.reconcile_ocr_results') as activate,patch('core.production_batch.time',
                        SimpleNamespace(time=lambda:rejected['next_read']['at']+1)),patch('core.release_manifest.build_release_manifest',
                        side_effect=AssertionError('OCR reads cannot depend on a gallery or listing package')):
                    outcomes=_execute_ocr_revisions(SimpleNamespace(job_dir=folder,plugin=plugin,config_path=''),intents,queue=enqueue)
                test.assertEqual({intents[0]['decision_id']:''},outcomes)
                test.assertEqual({(seed,1,row['source_sha256']):rejected['next_read']},activate.call_args.kwargs['read_sources'])
                for _ in range(2):activate.call_args.kwargs['queue'](seed,'func',1,row['source_sha256'],'original',row['source_sha256'])
                test.assertEqual(1,sum(i['role']=='func' for i in BatchLedger(ledger.path).revision_intents(key)))
                test.assertEqual('running',ledger.rows()[0]['state'])
                ledger.complete(lease,state='exception')
                # Two late originals can both name the provisional size slot before gallery allocation settles.
                for index,sha in ((2,'a'*64),(3,'b'*64)):
                    intent=dict(authority='ocr',child=seed,role='size',source_index=index,source_sha256=sha,
                                reason='Original OCR result settled',ocr_job_id=f'ocr-{index}',source_revision=sha)
                    test.assertTrue(ledger.queue_revision(key,f'settled-{index}',intent))
                    test.assertFalse(ledger.queue_revision(key,f'settled-{index}',intent))
                test.assertEqual({2,3},{i['source_index'] for i in ledger.revision_intents(key) if i['role']=='size'})
    from core.final_source_intents import _read_layout_text
    heading={'available':True,'lines':['TWIN SIZE'],'job_id':'whole','endpoint':'https://fixture.invalid/late'}
    pixels={'caption_layout':False,'dimension_regions':[],'caption_regions':[]}
    numbers=['12 in','31 in','4 in']
    coarse={**heading,'lines':numbers,'text_positions':[dict(text=v,box=[3,4,992,984]) for v in numbers]}
    marks={**pixels,'caption_regions':[{'box':[50,70,155,110],'rotation':0}]}
    deferred=_read_layout_text(path,marks,root,None,original=None,transcription=coarse,
                               replace_failed=False,settings={},allow_submit=False)
    test.assertEqual(4,len(deferred['next_read']['regions']))
    def region_read(path,*,original=None,regions,**kwargs):
        if original:return heading
        return {'available':False,'lines':[],'job_id':'regions','regions':regions,'endpoint':heading['endpoint']}
    with patch('core.final_source_intents.ocr_evidence_for_image',side_effect=region_read) as read:
        waiting=_read_layout_text(path,pixels,root,None,original=heading,transcription=heading,
                                  replace_failed=False,settings={},allow_submit=False)
        test.assertEqual(('whole',4),(waiting['job_id'],len(waiting['next_read']['regions'])))
        read.assert_not_called()
        waiting['next_read']['at']=100.0
        with patch('core.final_source_intents.time.time',return_value=99.0):
            test.assertEqual(waiting,_read_layout_text(path,pixels,root,None,original=waiting,transcription=None,
                             replace_failed=False,settings={},allow_submit=True))
            read.assert_not_called()
        late=_read_layout_text(path,pixels,root,None,original=waiting,transcription=None,
                               replace_failed=False,settings={},allow_submit=True)
        test.assertEqual(('whole','regions'),(late['whole_image_job_id'],late['job_id']))
        test.assertEqual(4,len(late['regions']))
        test.assertEqual(2,read.call_count)
        test.assertEqual('whole',read.call_args_list[0].kwargs['original']['job_id'])
        test.assertEqual(waiting['next_read']['regions'],read.call_args_list[1].kwargs['regions'])
