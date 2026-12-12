"""Behavior regressions for the B1-B5 handoff; external transports stay offline."""
from tests.offline_guard import install
install()
from contextlib import contextmanager,closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json, os, unittest, time, threading
from core.batch_ledger import BatchLedger, admit_paid_request
from core.io import write_json, read_json


@contextmanager
def enrolled(*,canonical=False,ledger_name='ledger.sqlite'):
    with TemporaryDirectory() as tmp:
        root=Path(tmp);ledger=BatchLedger(root/ledger_name);job=root/'job'
        if canonical:
            from core.paths import FACTORY_ROOT
            assert (FACTORY_ROOT/'sitecustomize.py').is_file(),'Disposable copied source required'
            ledger=BatchLedger(FACTORY_ROOT/'runtime/production.sqlite')
            assert not ledger.path.exists(),'Never replace an existing ledger'
        ledger.create(policy={'max_attempts':3},source_revision='fixture')
        write_json(job/'job.json',{'config_path':''})
        row=ledger.enqueue({'seller_id':'fixture','seed_asin':'B000000001','category':'artificial_tree'},job)
        ledger.initialized(row['id']);row=ledger.claim(ttl=120)
        with patch.dict(os.environ,FACTORY_BATCH_DB=str(ledger.path),FACTORY_BATCH_JOB=row['id'],FACTORY_BATCH_LEASE=row['lease']), \
             patch.object(BatchLedger,'require_workspace'),patch('core.production_batch.production_revision',return_value='fixture'), \
             patch('core.io.assert_execution_environment'):
            try:yield ledger,row,job
            finally:
                if canonical:ledger.path.unlink(missing_ok=True)


class RemediationExecutionTests(unittest.TestCase):
    def test_cli_dispatches_only_two_named_orders(self):
        from scripts.factory import build_parser
        from io import StringIO
        from contextlib import redirect_stdout
        with TemporaryDirectory() as tmp, patch.object(BatchLedger,'require_workspace'):
            root=Path(tmp)
            actual=BatchLedger(root/'scoped.sqlite')
            actual.create(policy={'workers':3},source_revision='fixture')
            other=actual.enqueue({'purpose':'selected_production','category':'bed_frame','seller_id':'fixture',
                'seed_asin':'B000000001','child_ids':['B000000001']},root/'formal')
            actual.initialized(other['id'])
            config=root/'fixture.env'
            config.write_text('COPY_AI_MODEL=fixture',encoding='utf8')
            manifest=root/'freeze.json'
            write_json(manifest,{'jobs':[{'purpose':'image_test','category':'bed_frame','config_path':str(config),
                'seed_asin':f'B{i:09d}','child_ids':[f'B{i:09d}',f'B{i+1:09d}']} for i in (2,4)]})
            parser=build_parser()
            args=parser.parse_args(['batch','freeze','--input',str(manifest),'--state',str(actual.path)])
            with redirect_stdout(StringIO()) as out:args.func(args)
            keys=[r['id'] for r in json.loads(out.getvalue())['enrollment_results']]
            self.assertEqual(2,len(set(keys)))
            with self.assertRaisesRegex(ValueError,'第 1 行与既有图片测试重合'):args.func(args)
            for flags,scope in ((['--order-ids',*keys],keys),(['--order-id',keys[0]],keys[:1])):
                args=parser.parse_args(['batch','run','--state',str(actual.path),'--first-pass',*flags])
                with patch('core.production_batch.run_batch') as dispatch,redirect_stdout(StringIO()):args.func(args)
                self.assertEqual(tuple(scope),dispatch.call_args.kwargs['job_ids'])
                self.assertTrue(dispatch.call_args.kwargs['first_pass'])
            claims=[actual.claim(ttl=120,keys=keys,first_pass=True) for _ in keys]
            self.assertEqual(set(keys),{r['id'] for r in claims})
            self.assertIsNone(actual.claim(ttl=120,keys=keys))
            for r in claims:actual.complete(r,state='completed')
            actual.begin_action(keys[0],'correct-view',{'reason':'Frozen inspection found overlapping copy'})
            actual.queue_revision(keys[0],'correct-view',dict(child='B000000002',role='func',candidate_sha256='original',revision=1))
            self.assertIsNone(actual.claim(ttl=120,keys=keys,first_pass=True))
            self.assertEqual(keys[0],actual.claim(ttl=120,keys=keys)['id'])
            self.assertIsNone(actual.claim(ttl=120,keys=keys))
            self.assertEqual('queued',next(r['state'] for r in actual.rows() if r['id']==other['id']))
            from tests.frozen_first_round import capture
            from core.io import file_sha256
            inventory=[{'品类':'cabinet','子体':'child','图位':role} for role in ('func','scene','size')]
            inventory[0]['专项']='倒影'
            received=root/'original.png'
            from tests.image_boundary_fixture import native_bytes
            received.write_bytes(native_bytes((32,32)))
            receipt=root/'original.json'
            write_json(receipt,{'request_audit':{'logical_task_id':'generate:child:func','revision_mode':'initial',
                'attempt_id':'original-post'},'status':'finalized','raw_sha256':file_sha256(received)})
            gallery=[{'子体':'child','源图':'source_00','原图SHA256':'e'*64}]
            first=capture(inventory,[{**inventory[0],'首笔实发号':'original-post'},{**inventory[1],'首轮规划':'未形成'}],
                          gallery=gallery,version='sealed')
            self.assertEqual('仅登记请求号',first['slots'][0]['dispatch'])
            observation={**inventory[0],'原回执':str(receipt),'原生回图':str(received),'专项结果':'未覆盖',
                         '商品事实':'正确','核心用途':'达成','设计执行':'有偏差','判断依据':'安装步骤完整，编号重复'}
            later=[]
            for group in ('补图','固定规划对照'):
                path=root/(group+'.json')
                write_json(path,{'request_audit':{'logical_task_id':'generate:child:scene','attempt_id':group},
                                 'status':'finalized','raw_sha256':file_sha256(received)})
                later.append({**inventory[1],'原回执':str(path),'原生回图':str(received),'组别':group,
                              '商品事实':'正确','核心用途':'达成','设计执行':'完整'})
            late=capture(inventory,[observation,{**inventory[1],'图位':'func_02'},*later],previous=first,gallery=gallery)
            self.assertEqual((3,0,1),(first['expected'],first['native'],late['native']))
            self.assertEqual(('sealed',1,1),(late['version'],len(late['supplements']),len(late['controls'])))
            self.assertEqual('response_received',late['slots'][0]['phase'])
            self.assertFalse(late['all_returned'])
            self.assertFalse(late['source_coverage']['complete'])
            self.assertEqual((1,{'未覆盖':1}),(late['usable'],late['focus']))
            self.assertEqual({'缺图':2,'可用待优化':1},late['quality'])
            self.assertEqual((33.33,100,100,0,33.33,0),tuple(late['metrics'][k]['percent'] for k in
                ('首轮出图率','商品事实正确率','核心用途达成率','设计完整执行率','实际可用率','必要重做率')))
            self.assertEqual([1,1],[v['usable'] for v in late['comparisons'].values()])
            review={**inventory[0],'商品事实':'错误','处置建议':'重做','判断依据':'木箱代替了实际底座，补同子体底座特写'}
            wrong=capture(inventory,[review],previous=late,gallery=gallery)
            self.assertEqual((0,1,1),(wrong['usable'],wrong['quality']['不宜使用'],wrong['actions']['重做']))
            redundant=capture(inventory,[dict(review,商品事实='正确',核心用途='未达成',处置建议='省略',
                              判断依据='局部近摄未展示房间，本子体已有完整场景')],previous=late,gallery=gallery)
            self.assertEqual((0,0),(redundant['usable'],redundant['metrics']['必要重做率']['count']))
            ungraded=capture(inventory,[dict(observation,商品事实='')],previous=first,gallery=gallery)
            self.assertIsNone(ungraded['metrics']['实际可用率']['percent'])
            self.assertEqual(1,ungraded['metrics']['商品事实正确率']['pending'])
            self.assertEqual([['child','func_02']],late['later_discovered'])
            with self.assertRaisesRegex(ValueError,'mismatch'):
                capture(inventory,[{**observation,'首笔实发号':'replacement-post'}],previous=first,gallery=gallery)
            self.assertFalse(actual.requeue(keys[1],review_revision='new-source',explicit=True))
            self.assertTrue(actual.requeue(keys[1],review_revision='new-source',explicit=True,source_review=True))
            self.assertFalse(actual.requeue(keys[1],review_revision='new-source',explicit=True,source_review=True))
            self.assertEqual(keys[1],actual.claim(ttl=120,keys=keys)['id'])

    def test_missing_planning_receipt_fences_changed_role_owners(self):
        from core.planning_journal import PlanningJournal
        from core.service_response import request_admission_scope,ServiceOutcomeUnknown
        with enrolled() as (ledger,row,job):
            path=job/'reports/visual_design_kit_traces/B1/attempt_budget.json'
            journal=PlanningJournal(path,child='B1',scope_key='same-order')
            first=journal.reserve('plan',context={'trace':'original'})
            with request_admission_scope(path,first):admit_paid_request('planning')
            path.unlink()
            journal=PlanningJournal(path,child='B1',scope_key='same-order')
            changed=journal.reserve('plan',context={'roles':['func'],'trace':'changed'})
            with request_admission_scope(path,changed),self.assertRaises(ServiceOutcomeUnknown):admit_paid_request('planning')
            self.assertEqual(1,ledger.cost()['admitted_requests'])

    def test_original_ledger_schema_upgrade_preserves_admission_and_requires_snapshot(self):
        from core.workspace_maintenance import pause_for_maintenance,backup_workspace,migrate_ledger,restore_isolated
        import sqlite3
        with enrolled() as (ledger,row,job):
            ledger.reserve(key=row['id'],lease=row['lease'],service='copy',request_id='retain-unknown')
            ledger.complete(row,state='exception');ledger.pause()
            absent=job.parent/'deleted-original'
            missing=ledger.enqueue({'seed_asin':'B000000002'},absent);ledger.initialized(missing['id'])
            # Disposable schema-3 fixture, not the real workspace.
            with closing(sqlite3.connect(ledger.path)) as db,db:
                db.execute('ALTER TABLE admissions DROP COLUMN operation');db.execute('ALTER TABLE alerts DROP COLUMN delivery')
                db.execute('ALTER TABLE jobs DROP COLUMN execution_seconds');db.execute('ALTER TABLE jobs DROP COLUMN execution_end')
                db.execute('UPDATE batch SET schema=3,paused=0')
            with self.assertRaises(ValueError):ledger.settings()
            pause_for_maintenance(ledger,decision_id='maintenance',reason='Explicit original-schema maintenance')
            snapshot=job.parent/'schema3-backup';saved=backup_workspace(ledger,snapshot,decision_id='snapshot',reason='Original identity preservation')
            self.assertFalse(saved['complete'])
            self.assertEqual({missing['id']:absent},{key:Path(path) for key,path in saved['missing_roots'].items()})
            self.assertFalse(absent.exists(),'Missing roots must not be recreated by locking or backup')
            restored=job.parent/'restored';restore_isolated(snapshot,restored)
            self.assertFalse((restored/'orders'/missing['id']).exists())
            result=migrate_ledger(ledger,snapshot=snapshot,decision_id='upgrade',reason='Explicit maintenance in fixture')
            self.assertEqual(['retain-unknown'],result['unresolved_admissions'])
            self.assertEqual(1,ledger.cost()['admitted_requests']);self.assertTrue(ledger.settings()['paused'])
            self.assertEqual({row['id'],missing['id']},{r['id'] for r in ledger.rows()})
            self.assertEqual('exception',next(r for r in ledger.rows() if r['id']==missing['id'])['state'])
            self.assertFalse(absent.exists())

    def test_lost_service_sidecar_recovers_original_body_without_resend(self):
        from core.service_response import perform_request,start_submission
        from core.workspace_maintenance import recover_service_sidecar
        with enrolled() as (ledger,row,job):
            root=job/'reports/copy_requests'
            def send():admit_paid_request('copy');start_submission();return b'original paid body'
            perform_request(root,['copy:B1'],{'model':'fixture'},send)
            with ledger.transaction() as db:admission=dict(db.execute('SELECT * FROM admissions').fetchone())
            Path(admission['receipt']).unlink();ledger.complete(row,state='exception');ledger.pause()
            recover_service_sidecar(ledger,admission['id'],reason='Recover original bound body from original admission')
            self.assertEqual(b'original paid body',perform_request(root,['copy:B1'],{'model':'fixture'},lambda: self.fail('No second POST')))
            self.assertEqual(1,ledger.cost()['admitted_requests'])

    def test_child_galleries_plan_independently_and_keep_their_own_colors(self):
        from copy import deepcopy
        from threading import Barrier
        from core import visual_design_kit as kits
        from tests.test_image_branch_v1 import classified_workspace,_Plugin,_family,_planner_payload,planner_wire
        with classified_workspace() as (job,intents):
            family=_family();second=deepcopy(family['family']['children'][0]);second['asin']='B000000002'
            second['title']='Coffee brown bathroom cabinet'
            family['family']['children'].append(second);calls={};both_planning=Barrier(2)
            def plan(prompt,images,**kw):
                request=json.loads(prompt.split('\n',1)[1]);self.assertNotIn('family_design',request)
                self.assertTrue(any('Omit incidental people' in rule and 'use of the sold product' in rule for rule in request['category_guidance']))
                coffee=request['product_identity']['title']==second['title']
                calls[coffee]=prompt;both_planning.wait(timeout=8)
                color,ink=('#DBE9EE','#182023') if coffee else ('#F4F2EE','#273D51')
                self.assertNotIn('#273D51' if coffee else '#182023',prompt)
                raw=_planner_payload(intents);art=raw['family_art_direction']
                art['palette_direction']={'room':{'wall':color}}
                art['graphic_direction']['text_color']=ink
                art['typography_direction']['font_family']='DM Sans' if coffee else 'Inter'
                text=json.dumps(planner_wire(raw));observer=kw['attempt_observer']
                observer({'event':'request_count','physical_request_count':1})
                observer({'status':'success','provider':'fixture','model':'fixture','response_text':text})
                return text
            with patch.object(kits,'read_product_family',return_value=family), \
                 patch('core.run_scope.execution_children',return_value=['B000000001','B000000002']), \
                 patch.object(kits,'_intents_by_child',return_value={c['asin']:deepcopy(intents) for c in family['family']['children']}), \
                 patch.object(kits,'gemini_stream_generate',side_effect=plan):
                result=kits.build_visual_design_kits(job_dir=job,plugin=_Plugin(),workers=2)
            self.assertFalse(result['failures'],result['failures']);self.assertEqual(2,len(calls))
            first,second=[result['children'][key] for key in ('B000000001','B000000002')]
            self.assertNotEqual(first['family_design_id'],second['family_design_id'])
            for row,color,ink,font in [(first,'#F4F2EE','#273D51','Inter'),(second,'#DBE9EE','#182023','DM Sans')]:
                art=row['family_art_direction']
                self.assertEqual((color,ink,font),(art['palette_direction']['room']['wall'],art['graphic_direction']['text_color'],art['typography_direction']['font_family']))
                self.assertTrue(kits._planner_trace_current(job,row))
            self.assertFalse((job/'reports/family_design').exists())
            wrong_child={**first,'child':second['child']}
            self.assertFalse(kits._planner_trace_current(job,wrong_child))
            tampered=deepcopy(second);tampered['family_art_direction']['typography_direction']['font_family']='Changed after planning'
            with self.assertRaises(kits.VisualDesignKitError):kits.validate_visual_design_kit_row(tampered,job_dir=job)

    def test_original_revision_worker_recovers_body_and_consumes_decision_once(self):
        from contextlib import ExitStack
        import psutil
        from core import production_batch as batch,image_generation as generation,image_response as responses
        from core.candidate_state import current_candidate,commit_candidate_output
        from tests.audit_delivery_fixture import provider_candidate_fixture
        from tests.current_image_contract_fixture import current_prompt_artifact
        from tests.test_status_revision_contract import _job
        from tests.image_boundary_fixture import native_bytes
        with enrolled(canonical=True) as (ledger,row,job), ExitStack() as stack:
            stack.enter_context(patch('core.image_resources._system_memory_bytes',return_value=(32*1024**3,20*1024**3)))
            stack.enter_context(patch('core.image_resources._LEDGER',job.parent/'image-reservations.json'))
            ledger.attach_process(row,os.getpid(),psutil.Process().create_time());_job(job)
            write_json(job/'job.json',{'protocol_version':'6.0','config_path':'','category_id':'bathroom_cabinet',
                       'product_type':'BATHROOM_CABINET','seed_asin':'B000000001','brand':'Fixture',
                       'sku_prefix':'FIX','image_root':str(job/'images'),'r2_prefix':'fixture'})
            task,parent,_=provider_candidate_fixture(job,'main');artifact=current_prompt_artifact(job,task)
            with ledger.transaction() as db:
                spec=json.loads(row['spec']);spec.update(category='bathroom_cabinet',config_path='',config_semantics_sha256='fixture')
                db.execute('UPDATE jobs SET spec=?',(json.dumps(spec),))
            ledger.record_execution(row,0,finished=True);ledger.complete(row,state='exception')
            intent={'child':task['child'],'role':task['role'],'candidate_sha256':parent['candidate_sha256'],
                    'task_fingerprint':task['task_fingerprint'],'prompt_sha256':artifact['prompts'][0]['prompt_sha256'],
                    'reason':'Fix the exact factual issue','revision_mode':'full_redraw','revision':1,'outcome':'pending'}
            ledger.begin_action(row['id'],'one-revision',{'reason':intent['reason']});ledger.queue_revision(row['id'],'one-revision',intent)
            sent=[];original_recover=responses.recover_response;downstream=[]
            def arrive(runtime,**kwargs):
                saved=original_recover(runtime,**kwargs)
                if saved:return saved
                audit={'request_id':'offline-revision','provider':'synthetic-provider','model':'synthetic-model',
                       'endpoint':'https://fixture.invalid/images/edits','logical_task_id':runtime['logical_task_id'],
                       'response_binding':responses.response_binding(runtime),
                       'inputs':[{'original_sha256':r['sha256'],'sent_sha256':r['sha256']} for r in runtime['generation_references']]}
                receipt=responses.begin_response(responses.response_directory(runtime),provider='synthetic-provider',audit=audit)
                audit['receipt_path']=str(receipt)
                admit_paid_request('image',receipt.stem,receipt_path=receipt);responses.submit_response(receipt,audit)
                sent.append(receipt);responses.save_response(receipt,native_bytes((1600,1600)),audit)
                raise KeyboardInterrupt('Crash after saved original body')
            for name,value in [('require_current_image_branch',None),('read_image_tasks',{'tasks':[task]}),
                               ('read_image_prompts',artifact),('provider_order',[])]:
                stack.enter_context(patch.object(generation,name,return_value=value))
            stack.enter_context(patch.object(generation,'recover_response',side_effect=arrive))
            stack.enter_context(patch.object(batch,'configuration_revision',return_value='fixture'))
            from core.publish import _export_final_pics
            def export(*args,**kwargs):
                family={'parent_asin':'B000000002','children':[{'asin':task['child']}]}
                with patch('core.product_family.read_product_family',return_value={'family':family}):
                    return _export_final_pics(*args,**kwargs)
            stack.enter_context(patch('core.publish._export_final_pics',side_effect=export))
            manifest={'rows':[{'child':task['child'],'role':'main','final_decision':'approved'}]}
            def release(**kwargs):
                from core.release_manifest import RELEASE_ARTIFACT
                write_json(job/'reports'/RELEASE_ARTIFACT,manifest)
                return manifest
            stack.enter_context(patch('core.release_manifest.build_release_manifest',side_effect=release))
            summary=stack.enter_context(patch('core.production._write_summary'))
            stack.enter_context(patch('core.production.run_job',side_effect=lambda *a,**k:downstream.append('original-nine-stage-controller')))
            first=ledger.claim(ttl=120)
            with self.assertRaises(KeyboardInterrupt):batch._worker(ledger.path,first['id'],first['lease'])
            ledger.complete(first,state='retry');second=ledger.claim(ttl=120)
            batch._worker(ledger.path,second['id'],second['lease'])
            self.assertEqual(1,len(sent));self.assertEqual(1,ledger.cost()['admitted_requests'])
            self.assertEqual([],ledger.revision_intents(row['id']));self.assertEqual(1,current_candidate(job,task)['candidate_revision'])
            self.assertEqual([],downstream)
            self.assertEqual(manifest,summary.call_args.kwargs['release'])
            self.assertTrue((job/'Fianl_pics'/'B000000002'/task['child']/'main.png').is_file())
            # A replay after completion resumes normal production, never allocates revision 2.
            ledger.complete(second,state='retry');third=ledger.claim(ttl=120)
            batch._worker(ledger.path,third['id'],third['lease'])
            self.assertEqual(1,len(sent));self.assertEqual(1,current_candidate(job,task)['candidate_revision'])
            ledger.complete(third,state='exception')
            from core.planning_journal import journal_path
            from core.visual_design_kit import _kit_identity,planning_revision_inputs_current
            from core.status import input_revision_id
            snapshot={'image_briefs':[{'role':task['role'],'status':'pending'}],'output_inventory':[{'role':task['role']}]}
            first_id=_kit_identity('family','lifestyle',[],[],[],snapshot,{})
            path=journal_path(job,task['child']).parent/'work-original'/('response-'+input_revision_id(snapshot)+'.json')
            write_json(path,snapshot)
            ledger.begin_action(row['id'],'planning-review',{'action':'planning_review','reason':'Correct the incomplete mask'})
            ledger.queue_revision(row['id'],'planning-review',{'authority':'planning','child':task['child'],
                'role':task['role'],'visual_design_kit_id':first_id,
                'revision_note':'Correct the incomplete mask','outcome':'pending'})
            target=ledger.revision_intents(row['id'])[0]
            write_json(job/'source/product_family_v3.json',{'family':{'children':[{'asin':task['child']}]}})
            receipt_book=journal_path(job,task['child'])
            book=read_json(receipt_book) if receipt_book.exists() else {}
            write_json(receipt_book,book);before=batch.review_revision(job,ledger=ledger,target=target)
            arrived={'phase':'ready','origin':{'kind':'tool','content_id':'accepted','packet':{'response_sha256':'a'*64}}}
            book.setdefault('roles',{})['other_role']=arrived;write_json(receipt_book,book)
            self.assertEqual(before,batch.review_revision(job,ledger=ledger,target=target))
            book['roles'][task['role']]=arrived;write_json(receipt_book,book)
            self.assertNotEqual(before,batch.review_revision(job,ledger=ledger,target=target))
            kit={'child':task['child'],'family_design_id':'family','main_image_policy':'lifestyle','source_references':[],
                 'product_claims':[],'approved_design_references':[],'design_context':{},'visual_design_kit_id':'current-kit',
                 'input_revision_id':'recompiled-prompt','image_briefs':[{'role':task['role'],'status':'ready'}],
                 'planner':{'role_origins':{task['role']:{'kind':'tool'}}}}
            self.assertFalse(planning_revision_inputs_current(job,{**kit,'product_claims':[{'text':'new fact'}]},first_id))
            fourth=ledger.claim(ttl=120)
            with patch('core.visual_design_kit._read_previous',return_value={task['child']:kit}), \
                 patch('core.visual_design_kit.planning_revision_inputs_current',side_effect=[True,False]), \
                 patch('core.visual_design_kit.preflight_planning_tasks') as live_sources, \
                 patch('core.visual_design_kit._review_seen',side_effect=[False,True]), \
                 patch('core.production.run_job') as run:
                batch._worker(ledger.path,fourth['id'],fourth['lease'])
                self.assertEqual(['brief'],run.call_args_list[0].kwargs['stages'])
                self.assertFalse(run.call_args_list[0].args[0].production)
                self.assertFalse(run.call_args_list[0].args[0].child_ids)
                self.assertEqual('current-kit',run.call_args_list[0].args[0].planning_tasks[0]['visual_design_kit_id'])
                self.assertEqual(1,run.call_count)
                self.assertEqual(task['role'],live_sources.call_args.args[2][0]['role'])
            # An unchanged design cannot justify a duplicate redraw. Editing the
            # received pixels does use a different base and a specific correction.
            selected={**intent,**target,'planned_parent':{'sha256':'a'*64},'prompt_sha256':'p'}
            req=run.call_args.args[0]
            with patch('core.visual_design_kit._read_previous',return_value={task['child']:kit}), \
                 patch('core.visual_design_kit.planning_revision_inputs_current',return_value=True), \
                 patch('core.visual_design_kit._review_seen',return_value=True), \
                 patch('core.image_prompt_compiler.refresh_reviewed_slot',return_value=task), \
                 patch('core.image_prompt_compiler.read_image_prompts'), \
                 patch('core.image_prompt_compiler.prompt_for_task',return_value={'prompt_sha256':'p'}), \
                 patch.object(generation,'run_image_revision',return_value={'tasks':[]}) as edits:
                self.assertIn('unchanged',batch._execute_revision(ledger,row,req,{**selected,'revision_mode':'full_redraw'}))
                self.assertEqual(0,edits.call_count)
                batch._execute_revision(ledger,row,req,{**selected,'revision_mode':'targeted_edit'})
                self.assertEqual(1,edits.call_count)
            self.assertEqual([],ledger.revision_intents(row['id']))
            batch._settle(ledger,dict(ledger.rows()[0]))
            for role in ('size','scene'):
                ledger.begin_action(row['id'],role,{'reason':'Repair this role'})
                ledger.queue_revision(row['id'],role,{**intent,'role':role})
            def two(**kw):
                if kw['role']=='size':raise ValueError('Waiting for the bound size evidence')
                from core.status import logical_task_id,input_revision_id
                return {'tasks':[{'logical_task_id':logical_task_id('generate',child=kw['child'],role=kw['role']),
                                  'input_revision_id':input_revision_id([kw['child'],kw['role']])}]}
            fifth=ledger.claim(ttl=120)
            with patch.object(generation,'run_image_revision',side_effect=two) as runner:
                batch._worker(ledger.path,fifth['id'],fifth['lease'])
                self.assertEqual(['size','scene'],[c.kwargs['role'] for c in runner.call_args_list])
            batch._settle(ledger,dict(ledger.rows()[0]))
            waits=ledger.revision_intents(row['id'])
            self.assertEqual(['size'],[r['role'] for r in waits],[(r['role'],r.get('wait',{}).get('reason')) for r in waits])
            self.assertEqual('waiting',waits[0]['outcome'])
            last=ledger.rows()[0]
            self.assertFalse(ledger.requeue(row['id'],review_revision=batch.review_revision(job,ledger=ledger)))
            self.assertEqual('exception',last['state'])
            ledger.begin_action(row['id'],'function',{'reason':'Repair function independently'})
            ledger.queue_revision(row['id'],'function',{**intent,'role':'func'})
            sixth=ledger.claim(ttl=120)
            with patch.object(generation,'run_image_revision',side_effect=two) as runner:
                batch._worker(ledger.path,sixth['id'],sixth['lease'])
                self.assertEqual(['func'],[c.kwargs['role'] for c in runner.call_args_list])
            batch._settle(ledger,dict(ledger.rows()[0]),expired=True)
            self.assertIn('Waiting for the bound size evidence',ledger.rows()[0]['reason'])

    def test_activation_requires_live_registered_process_and_retains_late_body(self):
        import psutil
        from core.batch_ledger import AdmissionDenied,action_authority
        from core.release_manifest import RELEASE_ARTIFACT
        from core.imagegen_artifacts import publish_staged_imagegen_output
        from core.io import write_bytes_atomic
        with enrolled() as (ledger,row,job):
            with self.assertRaises(AdmissionDenied):write_json(job/'reports'/RELEASE_ARTIFACT,{'rows':[]},activation=True)
            ledger.attach_process(row,os.getpid(),psutil.Process().create_time())
            write_json(job/'reports'/RELEASE_ARTIFACT,{'rows':[]},activation=True)
            release=job/'reports'/RELEASE_ARTIFACT;before=release.read_bytes()
            staging=job/'images/main.png.pending';write_bytes_atomic(staging,b'original staged bytes')
            with ledger.transaction() as db:db.execute('UPDATE jobs SET lease_until=?',(time.time()-1,))
            with self.assertRaises(AdmissionDenied):write_json(job/'reports'/RELEASE_ARTIFACT,{'rows':[]},activation=True)
            with self.assertRaises(AdmissionDenied):publish_staged_imagegen_output(staging,job/'images/main.png')
            self.assertEqual(before,release.read_bytes());self.assertTrue(staging.is_file())
            self.assertFalse((job/'images/main.png').exists())
            # The raw response owner may retain late evidence without activating it.
            raw=job/'reports/image_responses/late.response';write_bytes_atomic(raw,b'late body')
            self.assertEqual(b'late body',raw.read_bytes())
            ledger.complete(row,state='exception')
            ledger.begin_action(row['id'],'review-current',{'reason':'Bound factual review'})
            with action_authority(ledger,'review-current'):write_json(job/'reports'/RELEASE_ARTIFACT,{'rows':[]},activation=True)
            self.assertEqual(0,ledger.cost()['admitted_requests'])

    def test_consistent_backup_isolated_restore_and_corruption_block(self):
        from core.workspace_maintenance import backup_workspace,verify_backup,restore_isolated
        from core.io import file_sha256,write_bytes_atomic
        import sqlite3,shutil
        with enrolled(ledger_name='ledger #100%.sqlite') as (ledger,row,job):
            ledger.reserve(key=row['id'],lease=row['lease'],service='copy',request_id='original-unknown')
            with self.assertRaises(ValueError):backup_workspace(ledger,job.parent/'bad',decision_id='backup',reason='test')
            ledger.record_execution(row,1,finished=True);ledger.complete(row,state='exception');ledger.pause()
            original=file_sha256(ledger.path);snapshot=job.parent/'snapshot'
            original_copy=shutil.copyfile;late=job/'reports/late.response';threads=[];ready=threading.Event()
            def arrive():
                ready.set();write_bytes_atomic(late,b'late original response')
            def copying(source,target,*args,**kwargs):
                if not threads:
                    thread=threading.Thread(target=arrive);threads.append(thread);thread.start()
                    self.assertTrue(ready.wait(2));self.assertFalse(late.exists())
                return original_copy(source,target,*args,**kwargs)
            with patch('core.workspace_maintenance.shutil.copyfile',side_effect=copying):
                result=backup_workspace(ledger,snapshot,decision_id='backup',reason='Isolated rehearsal')
            for thread in threads:thread.join(3);self.assertFalse(thread.is_alive())
            self.assertEqual(b'late original response',late.read_bytes())
            self.assertFalse(any(name.endswith('late.response') for name in result['files']))
            self.assertTrue(result['complete']);self.assertEqual(1,ledger.cost()['admitted_requests'])
            recovered=job.parent/'recovered';restore_isolated(snapshot,recovered)
            self.assertEqual(original,file_sha256(ledger.path))
            with closing(sqlite3.connect(recovered/'ledger.sqlite')) as db:
                self.assertEqual(row['id'],db.execute('SELECT id FROM jobs').fetchone()[0])
                self.assertEqual('original-unknown',db.execute('SELECT id FROM admissions').fetchone()[0])
                self.assertEqual(1,db.execute('SELECT paused FROM batch').fetchone()[0])
            self.assertFalse((recovered/'commit.json').exists())
            (snapshot/'orders'/row['id']/'job.json').write_text('changed',encoding='utf-8')
            with self.assertRaises(ValueError):verify_backup(snapshot)

    def test_paused_resident_waits_and_resume_dispatches(self):
        from tests.console_fixture import verify_revision_handoff
        verify_revision_handoff(self)
        from tests.console_fixture import verify_dispatcher_health
        verify_dispatcher_health(self)

    def test_elapsed_worker_time_is_recorded_across_resumes(self):
        with enrolled() as (ledger,row,job):
            ledger.record_execution(row,2,finished=True)
            with patch('core.batch_ledger.time.time',return_value=time.time()+86400):ledger.complete(row,state='retry')
            self.assertEqual(2,ledger.rows()[0]['elapsed'])
            with ledger.transaction() as db:db.execute('UPDATE jobs SET elapsed=999999,due=0')
            self.assertIsNotNone(ledger.claim(ttl=120))
        from core.production_batch import reconcile_operational_state
        from core.publish import publication_verification_due
        from core.batch_ledger import identity
        import csv
        with enrolled() as (ledger,row,job):
            policy={'retention_mode':'operator_managed','verification_max_age_seconds':60,'source':'Synthetic retained object'}
            write_json(job/'job.json',{'publication_policy':policy})
            url={'candidate_sha256':'a'*64,'object_key':'image.png','url':'https://fixture.invalid/image.png'}
            from tests.audit_delivery_fixture import record_public_get
            with patch('core.publish.time.time',return_value=time.time()-120):record_public_get(job,url,policy)
            self.assertTrue(publication_verification_due(job,[url],policy))
            self.assertFalse(publication_verification_due(job,[{**url,'valid_until':str(time.time()-1)}],policy),
                'Actual URL expiry requires its original retention authority, not cache maintenance')
            (job/'images').mkdir()
            with (job/'images/_r2_image_urls.csv').open('w',newline='',encoding='utf-8') as h:
                w=csv.DictWriter(h,fieldnames=list(url));w.writeheader();w.writerow(url)
            ledger.complete(row,state='delivered',package='immutable-package');ledger.pause()
            reconcile_operational_state(ledger);self.assertEqual('delivered',ledger.rows()[0]['state'])
            ledger.pause(False);reconcile_operational_state(ledger);reconcile_operational_state(ledger)
            current=ledger.rows()[0];self.assertEqual('queued',current['state'])
            self.assertEqual(['publish','template'],json.loads(current['resume_stages']))
            self.assertEqual('immutable-package',current['package']);self.assertEqual(0,ledger.cost()['admitted_requests'])
            self.assertNotIn('publication_expired',{a['code'] for a in ledger.alerts()})
            maintenance=ledger.claim(ttl=30,key=current['id'])
            ledger.complete(maintenance,state='delivered',package=current['package'])
            url['verified_at']=str(time.time()-100)
            with (job/'images/_r2_image_urls.csv').open('w',newline='',encoding='utf-8') as h:
                w=csv.DictWriter(h,fieldnames=list(url));w.writeheader();w.writerow(url)
            reconcile_operational_state(ledger)
            self.assertEqual('delivered',ledger.rows()[0]['state'],'The same archive does not buy recurring verification indefinitely')
            # A fresh saved GET can arrive after the worker ended, with the CSV still unchanged.
            from core import publish
            recovered=dict(url);record_public_get(job,recovered,policy)
            reconcile_operational_state(ledger)
            resumed=ledger.claim(ttl=30,key=row['id']);self.assertIsNotNone(resumed)
            with patch.object(publish,'load_job',return_value={'publication_policy':policy}), \
                 patch.object(publish,'published_url_accessible',side_effect=AssertionError('repeated recovered GET')):
                self.assertTrue(publish.verify_publication_row(job,url))
            self.assertEqual(recovered['verification_receipt'],url['verification_receipt'])
            ledger.complete(resumed,state='delivered',package=current['package'])
            reconcile_operational_state(ledger);self.assertEqual('delivered',ledger.rows()[0]['state'])

    def test_notification_retry_deduplication_and_acknowledgement(self):
        from core.batch_notifications import deliver_once,run_notifications
        with enrolled() as (ledger,row,job):
            ledger.record_alert(row['id'],'published_link_failed','Private raw response must not leave the console')
            with patch.dict(os.environ,FACTORY_ALERT_WEBHOOK_URL='',FACTORY_ALERT_CHANNEL='unconfigured'):
                self.assertEqual('delivery_unconfigured',deliver_once(ledger)['status'])
            with patch.dict(os.environ,FACTORY_ALERT_CHANNEL='',FACTORY_ALERT_WEBHOOK_URL='https://fixture.invalid/webhook'):
                with patch('builtins.print'):
                    self.assertEqual('delivery_retry',deliver_once(ledger,send=lambda *_:(_ for _ in ()).throw(OSError()))['status'])
                self.assertEqual('idle',deliver_once(ledger,send=lambda *_:None)['status'])
                with patch('core.batch_ledger.time.time',return_value=time.time()+120):
                    messages=[];self.assertEqual('delivered',deliver_once(ledger,send=lambda u,p:messages.append(p))['status'])
                    self.assertNotIn('Private',json.dumps(messages))
                    self.assertEqual('idle',deliver_once(ledger,send=lambda *_:None)['status'])
            ledger.acknowledge(ledger.alerts()[0]['id'],decision_id='ack',reason='Seen')
            self.assertEqual('running',ledger.rows()[0]['state'])
            stopped=threading.Event();stopped.set()
            with patch('core.batch_notifications.deliver_once',side_effect=[{'status':'delivered'},{'status':'idle'}]) as transport:
                run_notifications(ledger,stopped)
                self.assertEqual(2,transport.call_count)
            with patch('core.batch_notifications.deliver_once',return_value={'status':'delivery_retry'}) as transport:
                run_notifications(ledger,stopped)
                self.assertEqual(1,transport.call_count)
            ledger.complete(row,state='exception',reason='Current exception')
            self.assertIsNone(ledger.claim_notice(channel_revision='fixture',recovering_jobs=[row['id']]))
            self.assertIsNone(next(a for a in ledger.alerts() if a['code']=='order_exception')['delivery'],
                'Waiting for authorized recovery must not consume notification attempts or acknowledge the user')
            ledger.requeue(row['id'],review_revision='current-recovery',explicit=True)
            self.assertIsNone(ledger.claim_notice(channel_revision='fixture'),'Recovered orders do not notify an old error')
            row=ledger.claim(ttl=120)
            waiting_subject=['source-as1','answer_required']
            ledger.complete(row,state='exception',reason='New manual decision',alert_subject=waiting_subject)
            notice=ledger.claim_notice(channel_revision='fixture');self.assertEqual('New manual decision',notice['message'])
            stamp=time.time()
            for i in range(5):
                with patch('time.time',return_value=stamp+4000*i):
                    if i:notice=ledger.claim_notice(channel_revision='fixture')
                    ledger.settle_notice(notice,delivered=False)
            event=next(a for a in ledger.alerts() if a['id']==notice['id'])
            self.assertEqual('channel_degraded',json.loads(event['delivery'])['status'])
            with patch('time.time',return_value=stamp+20000):
                recovered=ledger.claim_notice(channel_revision='fixture')
                self.assertEqual(notice['id'],recovered['id'])
                ledger.settle_notice(recovered,delivered=True)
                self.assertIsNone(ledger.claim_notice(channel_revision='fixture'))
            ledger.requeue(row['id'],review_revision='repeat-same-subject',explicit=True)
            row=ledger.claim(ttl=120)
            ledger.complete(row,state='exception',reason='Same decision with updated diagnostic',alert_subject=waiting_subject)
            self.assertIsNone(ledger.claim_notice(channel_revision='fixture'))
            current=next(a for a in ledger.alerts() if a['id']==notice['id'])
            self.assertEqual('Same decision with updated diagnostic',current['message'])
            self.assertEqual('delivered',json.loads(current['delivery'])['status'])

    def test_bootstrap_configuration_wakes_only_the_failed_service(self):
        from core.production_batch import review_revision
        from core.status import exception_recovery
        from core.copy_writer import CopyWriterError
        with enrolled() as (ledger,row,job):
            error=CopyWriterError('Copy credentials missing',reason_code='configuration_missing',request_outcome='not_sent')
            status,details=exception_recovery(error,stage='copy')
            failure={**details,'task_status':status,'stage':'copy','attempt':row['attempt']}
            write_json(job/'reports/batch_failure.json',failure)
            config={'DEEPSEEK_API_KEY':'first','GEMINI_API_KEY':'unrelated'}
            with patch('core.io.environment_values',return_value=config):
                original=review_revision(job,ledger=ledger)
                config['GEMINI_API_KEY']='changed'
                self.assertEqual(original,review_revision(job,ledger=ledger))
                config['DEEPSEEK_API_KEY']='repaired'
                self.assertNotEqual(original,review_revision(job,ledger=ledger))
            self.assertEqual('blocked',exception_recovery(TimeoutError('503 connection timeout'),stage='copy')[0])
            from core.batch_console import recover_authorized_order
            from core.batch_ledger import identity
            from core.service_response import perform_request,ServiceOutcomeUnknown
            receipts=job/'reports/copy_requests';owner='copy:B000000001'
            def disconnected():
                admit_paid_request('copy')
                raise TimeoutError('unknown remote outcome')
            with self.assertRaises(ServiceOutcomeUnknown):perform_request(receipts,[owner],{'input':'bound'},disconnected)
            receipt=next(receipts.glob('*.json'))
            write_json(job/'job_state.json',{'tasks':{owner:{'logical_task_id':owner,'owner_stage':'copy',
                'status':'blocked','reason_code':'remote_result_unknown','updated_at':__import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat()}}})
            ledger.complete(row,state='exception');ledger.pause()
            policy=ledger.settings()['policy']
            grant={'id':'approved-batch','jobs':[row['id']],'max_actions_per_order':1,'backoff_seconds':5,
                'expires_at':time.time()+3600,'duplicate_cost_risk_accepted':True}
            ledger.configure_dispatch({'recovery_authorization':grant},expected_revision=identity(policy),decision_id='standing',reason='User authorized bounded recovery')
            ledger.pause(False);current=ledger.rows()[0]
            from core.io import file_sha256
            view={'snapshot':'bound','receipts':[{'path':receipt.relative_to(job).as_posix(),'sha256':file_sha256(receipt),
                'owners':[owner],'status':'unknown','submitted_at':''}]}
            old_state=read_json(job/'job_state.json')
    def test_scoped_revision_intents_share_one_order_and_cannot_be_replayed(self):
        from core.image_tasks import IMAGE_TASK_ARTIFACT
        from core.io import write_jsonl
        from core.production_batch import _settle, review_revision
        with enrolled() as (ledger,row,job):
            ledger.complete(row,state='exception')
            intent={'child':'B1','role':'func','candidate_sha256':'old','revision':1,'outcome':'pending',
                    'task_fingerprint':'current','revision_mode':'full_redraw','original_candidate':{'path':'candidate','sha256':'x'}}
            ledger.begin_action(row['id'],'prior-plan',{'reason':'Redraw before the plan changed'})
            ledger.queue_revision(row['id'],'prior-plan',{**intent,'task_fingerprint':'earlier'})
            ledger.begin_action(row['id'],'decide-one',{'reason':'Fix exact text'})
            ledger.queue_revision(row['id'],'decide-one',intent)
            ledger.begin_action(row['id'],'decide-two',{'reason':'Fix the separate size banner'})
            ledger.queue_revision(row['id'],'decide-two',{**intent,'role':'size','candidate_sha256':'other'})
            ledger.begin_action(row['id'],'duplicate',{'reason':'Another click'})
            with self.assertRaises(ValueError):ledger.queue_revision(row['id'],'duplicate',intent)
            self.assertFalse(any(r['continue_queued_order'] for r in ledger.revision_intents(row['id'])))
            self.assertTrue(ledger.requeue(row['id'],review_revision='job-evidence-v3:independent-approval',explicit=True))
            self.assertTrue(ledger.revision_intents(row['id'])[0]['continue_queued_order'])
            next_row=ledger.claim(ttl=120)
            self.assertEqual([('decide-one','func',1),('decide-two','size',1)],
                [(r['decision_id'],r['role'],r['revision']) for r in ledger.revision_intents(row['id'])])
            ledger.revision_execution(row['id'],next_row['lease'],'decide-one')
            ledger.revision_execution(row['id'],next_row['lease'],'decide-one',completed=True)
            self.assertEqual(['decide-two'],[r['decision_id'] for r in ledger.revision_intents(row['id'])])
            ledger.revision_execution(row['id'],next_row['lease'],'decide-two',completed=True)
            ledger.complete(next_row,state='exception')
            self.assertEqual([],ledger.revision_intents(row['id']))
            ledger.begin_action(row['id'],'replay',{'reason':'Another click after completion'})
            with self.assertRaises(ValueError):ledger.queue_revision(row['id'],'replay',intent)
            first={'authority':'ocr','child':'B1','role':'scene','source_index':2,'ocr_job_id':'one',
                   'reason':'Original OCR result arrived'}
            latest={**first,'source_index':4,'ocr_job_id':'two','source_sha256':'a'*64}
            self.assertTrue(ledger.queue_revision(row['id'],'ocr-one',first))
            self.assertTrue(ledger.queue_revision(row['id'],'ocr-two',latest))
            self.assertFalse(ledger.queue_revision(row['id'],'ocr-two',latest))
            self.assertEqual([('ocr-one',2),('ocr-two',4)],[(r['decision_id'],r['source_index']) for r in ledger.revision_intents(row['id'])])
            waiting=ledger.claim(ttl=120)
            ledger.revision_execution(row['id'],waiting['lease'],'ocr-one',completed=True)
            proof=ledger.revision_intents(row['id'])[0]
            self.assertEqual('ocr-two',proof['decision_id'])
            ledger.revision_execution(row['id'],waiting['lease'],'ocr-two',waiting={
                'reason':'Awaiting corrected scene inputs','evidence':review_revision(job,ledger=ledger,target=proof)})
            ledger.complete(waiting,state='retry',count_retry=False)
            regular=ledger.claim(ttl=120)
            write_jsonl(job/'reports'/IMAGE_TASK_ARTIFACT,[{'child':'B1','role':'scene','task_fingerprint':'current'}])
            _settle(ledger,regular)
            self.assertTrue(ledger.requeue(row['id'],review_revision=review_revision(job,ledger=ledger)))
            self.assertEqual(['ocr-two'],[r['decision_id'] for r in ledger.revision_intents(row['id'])])
            from core.production_batch import settle_delivered_waits
            from core.release_manifest import RELEASE_ARTIFACT
            from core.io import file_sha256
            ledger.queue_revision(row['id'],'neighbor',{**latest,'child':'B2'})
            run=ledger.claim(ttl=120)
            ledger.revision_execution(row['id'],run['lease'],'neighbor',waiting={'reason':'Other child original pending','evidence':'other'})
            path=job/'Fianl_pics/F/B1/func.png';path.parent.mkdir(parents=True)
            path.write_bytes(b'original delivery');digest=file_sha256(path)
            slot={'child':'B1','role':'func','final_decision':'approved','local_path':'images/func.png','candidate_sha256':digest,
                  'source_sha256':'a'*64,'sent_source_attachments':[{'kind':'edit_base','phase':'delivered','original_sha256':'a'*64}]}
            source={'child':'B1','source_index':4,'source_sha256':'a'*64,'allocated_roles':['func']}
            write_json(job/'reports'/RELEASE_ARTIFACT,{'rows':[slot],'source_inventory_coverage':{'rows':[source]}})
            write_json(job/'job_state.json',{'tasks':{'generate:B1:func':{'status':'success','local_delivery_path':str(path),'candidate_sha256':digest}}})
            with patch('core.product_family.read_product_family',return_value={'family':{'parent_asin':'F'}}):
                path.write_bytes(b'wrong');self.assertEqual(0,settle_delivered_waits(ledger,run))
                path.write_bytes(b'original delivery');self.assertEqual(1,settle_delivered_waits(ledger,run))
                self.assertEqual(0,settle_delivered_waits(ledger,run))
            self.assertEqual(['neighbor'],[r['decision_id'] for r in ledger.revision_intents(row['id'])])
            self.assertEqual(0,ledger.cost()['admitted_requests'])

    def test_missing_receipt_and_changed_payload_do_not_repurchase(self):
        from core.service_response import perform_request,ServiceOutcomeUnknown,start_submission
        with enrolled() as (ledger,row,job):
            sent=[];root=job/'reports/copy_requests'
            def send():
                admit_paid_request('copy');start_submission();sent.append(1)
                raise TimeoutError('Remote accepted; result lost')
            with self.assertRaises(ServiceOutcomeUnknown):perform_request(root,['copy:B1'],{'model':'one'},send)
            original=next(root.glob('*.json'));original.unlink()
            for payload in ({'model':'one'},{'model':'two'}):
                with self.assertRaises(ServiceOutcomeUnknown):perform_request(root,['copy:B1'],payload,send)
            self.assertEqual(1,len(sent));self.assertEqual(1,ledger.cost()['admitted_requests'])
            with ledger.transaction() as db:
                admission=dict(db.execute('SELECT * FROM admissions').fetchone())
            binding=json.loads(admission['operation'])
            self.assertEqual(['copy:B1'],binding['owners'])
            self.assertEqual(original.stem,binding['receipt_snapshot']['id'])

    def test_received_service_result_recovers_without_another_admission(self):
        from core.production_batch import review_revision
        from core.service_response import perform_request, resolve_service_response, ServiceOutcomeUnknown, start_submission
        from tests.audit_delivery_fixture import verify_interrupted_get
        with enrolled() as (ledger,row,job):
            verify_interrupted_get(self,ledger,row,job)
        with enrolled() as (ledger,row,job):
            calls=[]
            def send():
                admit_paid_request('copy');start_submission();calls.append(1)
                raise TimeoutError('Provider outcome is unknown')
            root=job/'reports/copy_requests'
            with self.assertRaises(ServiceOutcomeUnknown):
                perform_request(root,['copy:B1'],{'model':'one'},send)
            receipt=next(root.glob('*.json'))
            receipt.with_suffix('.response').write_bytes(b'')
            with self.assertRaisesRegex(ValueError,'No saved service response'):
                resolve_service_response(receipt,action='recover_saved_response',reason='Empty sidecar')
            resolve_service_response(receipt,action='approve_one_retry',reason='Bounded test permit')
            before=review_revision(job,ledger=ledger)
            receipt.with_suffix('.response').write_bytes(b'')
            self.assertEqual(before,review_revision(job,ledger=ledger))
            receipt.with_suffix('.response').write_bytes(b'original body')
            self.assertNotEqual(before,review_revision(job,ledger=ledger))
            self.assertEqual(b'original body',perform_request(root,['copy:B1'],{'model':'one'},None))
            self.assertEqual(b'original body',perform_request(root,['copy:B1'],{'model':'one'},send))
            self.assertEqual('received',read_json(receipt)['status'])
            self.assertEqual('approve_one_retry',read_json(receipt)['resolution']['action'])
            self.assertEqual(1,len(calls));self.assertEqual(1,ledger.cost()['admitted_requests'])
            resolve_service_response(receipt,action='recover_saved_response',reason='Verified original body')
            self.assertEqual('approve_one_retry',read_json(receipt)['resolution_history'][-1]['action'])


if __name__=='__main__':unittest.main()
