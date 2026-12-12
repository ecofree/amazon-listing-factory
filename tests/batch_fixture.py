"""Current dispatch, spending and immutable delivery behavior checks."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

from core.batch_ledger import BatchLedger, AdmissionDenied
from core.io import read_json, write_json, file_sha256


def stalled_finalizer(task, output):
    time.sleep(10)


def verify_scoped_wakes(test):
    from core.production_batch import review_revision
    with TemporaryDirectory() as tmp:
        root=Path(tmp);ledger=BatchLedger(root/'scope.sqlite')
        ledger.create(policy={'workers':2},source_revision='before')
        rows=[]
        for i,kind in enumerate(('old_wait','content','legacy'),1):
            job=root/kind;write_json(job/'job.json',{})
            write_json(job/'job_state.json',{'tasks':{'generate:C:main':{'owner_stage':'generate','status':'blocked','reason_code':'conflicting_facts'}}})
            candidate=job/'saved.png';candidate.write_bytes(b'preserve successful pixels')
            row=ledger.enqueue({'seed_asin':f'B{i:09d}'},job);ledger.initialized(row['id']);worker=ledger.claim(ttl=60,key=row['id'])
            import os,psutil
            ledger.attach_process(worker,os.getpid(),psutil.Process().create_time())
            if kind=='old_wait':
                for n in (1,2):ledger.reserve(key=row['id'],lease=worker['lease'],service='image',request_id=str(n))
            revision='old-unscoped-hash' if kind=='legacy' else review_revision(job,ledger=ledger)
            ledger.complete(worker,state='exception',reason=kind,review_revision=revision)
            rows.append((row,revision,file_sha256(candidate)))
        # Reopen a pre-change workspace with exhausted order/workspace settings.
        with ledger.transaction() as db:
            db.execute("UPDATE batch SET policy=?", (json.dumps({'workers':2,'max_paid_calls':0,'budget_microunits':0}),))
            db.execute("UPDATE jobs SET state='waiting_budget',spec=json_set(spec,'$.max_paid_calls',0) WHERE id=?",(rows[0][0]['id'],))
        ledger.pause();ledger.rebind_source(expected='before',revision='after',decision_id='source',reason='Retire spending limits')
        formerly_waiting,content,legacy=rows
        test.assertEqual('queued',next(r['state'] for r in ledger.rows() if r['id']==formerly_waiting[0]['id']))
        test.assertEqual({'workers':2},ledger.settings()['policy'])
        test.assertFalse(ledger.requeue(content[0]['id'],review_revision=review_revision(Path(content[0]['path']),ledger=ledger)))
        test.assertFalse(ledger.requeue(legacy[0]['id'],review_revision=review_revision(Path(legacy[0]['path']),ledger=ledger)))
        test.assertTrue(ledger.settings()['paused'])
        ledger.pause(False)
        worker=ledger.claim(ttl=60,key=formerly_waiting[0]['id'])
        for n in range(8):
            ledger.reserve(key=worker['id'],lease=worker['lease'],service='image',request_id=f'resumed-{n}')
        test.assertEqual(10,ledger.cost()['admitted_requests'])
        ledger.complete(worker,state='completed')
        for row,_,digest in rows:test.assertEqual(digest,file_sha256(Path(row['path'])/'saved.png'))
def verify_closed_planning_receipt(test):
    from core import production_batch as batch
    from core.planning_journal import PlanningJournal,journal_path
    from tests.continuity_flow_fixture import fresh_family
    from core.run_scope import ensure_run_scope
    from core.planning_identity import journal_scope
    with fresh_family(count=1) as (job,_,family):
        child=family['family']['children'][0]['asin']
        ensure_run_scope(job_dir=job,child_ids=(child,))
        book=PlanningJournal(journal_path(job,child),child=child,scope_key=journal_scope(job,child))
        key=book.reserve('tool_calls',context={'roles':['scene'],'provider':'fixture'})
        book.physical(key,1);book.settle(key)
        ledger=BatchLedger(job.parent/'closed.sqlite')
        ledger.create(policy={},source_revision='closed-test')
        order=ledger.enqueue({'seed_asin':child},job)['id'];ledger.initialized(order)
        worker=ledger.claim(ttl=60,key=order)
        ledger.complete(worker,state='exception',reason='waiting',review_revision=batch.review_revision(job,ledger=ledger))
        book.resolve_request(key,reason='Administrative close',replacement=False)
        with patch.object(BatchLedger,'require_workspace'),patch.object(batch,'production_revision',return_value='closed-test'),patch(
                'core.batch_notifications.run_notifications',side_effect=lambda _,stop:stop.wait()),patch(
                'subprocess.Popen',side_effect=AssertionError('Administrative close started a worker')):
            for paused in (True,False):
                restarted=BatchLedger(ledger.path);restarted.pause(paused)
                batch.run_batch(restarted.path,drain=True,job_ids=[order],poll_seconds=.02)
                test.assertIsNone(restarted.claim(ttl=60,key=order))
                test.assertEqual([],restarted.revision_intents(order))
        test.assertEqual(1,book.read()['requests'][key]['physical_count'])
        test.assertEqual(0,ledger.cost()['admitted_requests'])


def verify_batch_contract(test):
    from tests.audit_recovery_fixture import verify_apify_auth_recovery
    verify_apify_auth_recovery(test)
    verify_scoped_wakes(test)
    verify_closed_planning_receipt(test)
    verify_selected_stage_batch(test)
    from tests.submission_fixture import verify_submission_boundaries
    verify_submission_boundaries(test)
    from tests.workspace_setup_fixture import verify_workspace_setup
    verify_workspace_setup(test)
    from tests.continuity_contract_fixture import verify_console_recovery, verify_batch_enrollment
    verify_console_recovery(test); verify_batch_enrollment(test)
    from core.batch_ledger import admit_paid_request
    with patch.dict('os.environ', {}, clear=True):
        with test.assertRaises(AdmissionDenied):admit_paid_request('copy','detached-attempt')
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        ledger = BatchLedger(root / 'batch.sqlite')
        ledger.create(policy={'workers':2,'currency':'USD','request_upper_bounds':{'image':100}},source_revision='fixture')
        row = ledger.enqueue({'seed_asin': 'B000000001'}, root / 'job')
        from core.production_batch import review_revision
        trace=root/'job/reports/visual_design_kit_traces/diagnostic.json'
        before=review_revision(root/'job');write_json(trace,{'log':'new diagnostic, not an operator decision'})
        test.assertEqual(before,review_revision(root/'job'),'Diagnostic trace changes must not wake paid work')
        ledger.initialized(row['id'])
        with ThreadPoolExecutor(2) as pool:
            claims = list(pool.map(lambda _: ledger.claim(ttl=30), range(2)))
        claims = [row for row in claims if row]
        test.assertEqual(1, len(claims))
        claimed = claims[0]
        def reserve(request):
            ledger.reserve(key=claimed['id'], lease=claimed['lease'], service='image', request_id=request)
        reserve('paid-once')
        with test.assertRaises(AdmissionDenied): reserve('paid-once')
        reserve('paid-twice')
        reserve('third-request')
        test.assertEqual(300,ledger.cost()['reserved_microunits'])
        from core.batch_ledger import REVIEW_PREFIX
        ledger.complete(claimed, state='exception', reason='unknown result', review_revision=REVIEW_PREFIX+'unchanged')
        with test.assertRaises(AdmissionDenied): reserve('stale-worker')
        test.assertFalse(ledger.requeue(claimed['id'], review_revision=REVIEW_PREFIX+'unchanged'))
        test.assertTrue(ledger.requeue(claimed['id'], review_revision=REVIEW_PREFIX+'operator-resolved'))
        second = ledger.claim(ttl=30)
        with test.assertRaises(AdmissionDenied): ledger.complete(claimed, state='delivered')
        ledger.pause()
        with test.assertRaises(AdmissionDenied):
            ledger.reserve(key=second['id'], lease=second['lease'], service='image', request_id='paused')
        test.assertIsNone(ledger.claim(ttl=1))
        from core.production_batch import create_batch
        with test.assertRaisesRegex(ValueError, 'limit'):
            create_batch(root / 'invalid.sqlite', {'policy': {'workers': 1,
                'job_timeout_seconds': 60, 'max_attempts': 1}, 'jobs': [{'seed_asin': 'B000000001',
                'category': 'artificial_tree', 'purpose': 'family_production', 'limit': 1}]})
    # Real transport admission and service storage share one physical attempt ID.
    from core.service_response import perform_request,ServiceOutcomeUnknown
    from core.io import read_json
    with TemporaryDirectory() as tmp:
        root=Path(tmp);ledger=BatchLedger(root/'joined.sqlite')
        ledger.create(policy={'workers':1,'currency':'USD',
            'request_upper_bounds':{'copy':100,'planning':100},'price_evidence':{'copy':'Synthetic fixture','planning':'Synthetic fixture'}},source_revision='fixture')
        from tests.workspace_fixture import enroll_test_workspace
        enroll_test_workspace(test,ledger)
        row=ledger.enqueue({'seed_asin':'B000000001'},root);ledger.initialized(row['id']);worker=ledger.claim(ttl=30)
        import os,psutil
        ledger.attach_process(worker,os.getpid(),psutil.Process().create_time())
        calls=[]
        def send():calls.append(admit_paid_request('copy'));return b'known response'
        with patch.dict('os.environ',{'FACTORY_BATCH_DB':str(ledger.path),'FACTORY_BATCH_JOB':row['id'],
                'FACTORY_BATCH_LEASE':worker['lease']}):
            with test.assertRaises(AdmissionDenied):admit_paid_request('copy','unowned-physical-id')
            from scripts.factory import _detect_category_for_asin
            with test.assertRaises(AdmissionDenied):_detect_category_for_asin('B000000001')
            test.assertEqual(0,ledger.cost()['admitted_requests'])
            for _ in range(2):test.assertEqual(b'known response',perform_request(root/'requests',['copy:A'],{'operation':'copy'},send))
            test.assertEqual(1,len(calls))
            receipt=next((root/'requests').glob('*.json'))
            test.assertEqual(str(receipt.resolve()),calls[0])
            test.assertEqual(1,ledger.cost()['admitted_requests'])
            posts=[]
            def duplicate():
                admit_paid_request('copy');posts.append('first POST')
                admit_paid_request('copy');posts.append('forbidden second POST')
                return b'invalid'
            for _ in range(2):
                with test.assertRaises(ServiceOutcomeUnknown):perform_request(root/'requests',['copy:B'],{'operation':'copy'},duplicate)
            test.assertEqual(['first POST'],posts)
            test.assertEqual(2,ledger.cost()['admitted_requests'])
            test.assertEqual(200,ledger.cost()['reserved_microunits'])
            test.assertTrue(any(read_json(p)['status']=='unknown' for p in (root/'requests').glob('*.json')))
            from core.planning_journal import PlanningJournal
            from core.service_response import request_admission_scope
            journal=PlanningJournal(root/'reports/planning/allowance.json',child='B1',scope_key='fixture' )
            identity=journal.reserve('plan',context={'trace':'reports/planning'})
            with request_admission_scope(journal.path,identity):
                test.assertEqual(str(journal.path.resolve())+'#'+identity,admit_paid_request('planning'))
                with test.assertRaises(AdmissionDenied):
                    with request_admission_scope(journal.path,'bypass'):test.fail('Nested scope admitted')
                with test.assertRaises(ServiceOutcomeUnknown):admit_paid_request('planning')
            test.assertEqual(3,ledger.cost()['admitted_requests'])
    # Standalone production cannot bypass the lease/budget owner, even fetch-only.
    from core.production import JobRunRequest, run_job, ProductionPipelineError
    from core.job import create_job
    from core.plugin import load_plugin
    with TemporaryDirectory() as tmp:
        plugin=load_plugin('bed_frame')
        job=create_job(plugin=plugin,seed_asin='B000000001',brand='Test',sku_prefix='TEST',out_root=tmp,gtin_exempt=True)
        with patch('core.production._run_stage') as execute:
            with test.assertRaisesRegex(ProductionPipelineError,'batch worker'):
                run_job(JobRunRequest(job_dir=job,plugin=plugin,production=True),stages=['fetch'])
            execute.assert_not_called()
        ledger=BatchLedger(Path(tmp)/'funded.sqlite')
        ledger.create(policy={'workers':1},source_revision='fixture')
        enroll_test_workspace(test,ledger)
        row=ledger.enqueue({'seed_asin':'B000000001'},job);ledger.initialized(row['id']);worker=ledger.claim(ttl=30)
        import os,psutil
        ledger.attach_process(worker,os.getpid(),psutil.Process().create_time())
        with patch.dict('os.environ',{'FACTORY_BATCH_DB':str(ledger.path),'FACTORY_BATCH_JOB':row['id'],
                'FACTORY_BATCH_LEASE':worker['lease']}), patch('core.production._run_stage') as execute:
            with test.assertRaisesRegex(ProductionPipelineError,'business preflight'):
                run_job(JobRunRequest(job_dir=job,plugin=plugin,production=True,upload=True,all_generation_tasks=True))
            execute.assert_not_called()
        test.assertEqual(0,ledger.cost()['admitted_requests'])
        from core.io import read_json
        preflight=read_json(job/'reports/template_preflight_business.json')
        test.assertEqual('blocked',preflight['status'])
        test.assertTrue(any('quantity' in r['field'] for r in preflight['coverage']['unfilled_required_fields']))
    # Real spawned process: even a finalizer that never cooperates must stop.
    from core.image_generation_executor import finalize_candidate
    from core.image_provider_common import CandidateCommitError
    started = time.monotonic()
    with patch('core.image_generation_executor._finalize_worker', stalled_finalizer):
        with test.assertRaises(CandidateCommitError):
            finalize_candidate({'deadline_monotonic': started + 0.35}, plugin=None)
    test.assertLess(time.monotonic() - started, 3)
    verify_delivery_contract(test)


def verify_selected_stage_batch(test):
    """Enrollment, execution and settlement all follow the declared task type."""
    import json
    from copy import deepcopy
    from core import batch_console, production, production_batch as batch
    from core.batch_ledger import identity
    from core.image_prompt_compiler import IMAGE_PROMPT_ARTIFACT
    from core.source_fetch import apify
    from core.io import read_json,utc_now
    from core.run_scope import RunScopeError, ensure_run_scope, read_run_scope
    from tests.continuity_flow_fixture import raw_product
    children=['B000000001','B000000002','B000000003'];selected=[children[0],children[2]]
    with TemporaryDirectory() as tmp,patch.object(BatchLedger,'require_workspace',return_value=None):
        root=Path(tmp);config=root/'offline.env';config.write_text('APIFY_TOKEN=synthetic\nAPIFY_ACTOR_ID=synthetic\n')
        policy={'max_attempts':3}
        spec={'seed_asin':children[0],'category':'bathroom_cabinet','seller_id':'fixture','brand':'Fixture',
              'sku_prefix':'EXACT','config_path':str(config),'purpose':'selected_production','child_ids':selected,'stages':['fetch']}
        ledger=batch.create_batch(root/'ledger.sqlite',{'policy':policy,'jobs':[spec]})
        test.assertEqual('accepted',ledger.enrollment_results[0]['status'])
        for invalid in ({'purpose':'production'},{'child_ids':[]},{'child_ids':[selected[0]]*2},
                        {'purpose':'family_production'}):
            with test.assertRaises(ValueError):
                batch.create_batch(ledger.path,{'policy':policy,'jobs':[{**spec,**invalid}]})
        ledger.pause(False);row=ledger.claim(ttl=60);job=Path(row['path']);calls=[]
        full_members=['B000000004','B000000005','B000000006']
        class Client:
            def fetch_product(self,asin):
                calls.append(asin)
                return raw_product(asin,children if asin in children else full_members)
        with patch.dict('os.environ',{},clear=False),patch.object(apify,'ApifyClient',return_value=Client()):
            batch._worker(str(ledger.path),row['id'],row['lease'])
            test.assertEqual(selected,calls)
            test.assertEqual(selected,read_run_scope(job)['selected_children'])
            batch._worker(str(ledger.path),row['id'],row['lease'])
            test.assertEqual(selected,calls,'Resume must reuse current selected facts without a source request')
        test.assertFalse(read_run_scope(job)['family_complete_required'])
        with test.assertRaises(RunScopeError):ensure_run_scope(job_dir=job,production=True)
        progress=batch_console.evidence(ledger,row['id'])['family_progress']
        test.assertEqual((3,2,2,[]),(progress['discovered_count'],progress['target_count'],progress['facts_ready_count'],progress['pending_members']))
        summary=read_json(job/'reports/production_summary_v3.json');state=read_json(job/'job_state.json')
        test.assertEqual('success',summary['workflow_status'])
        # An earlier successful fetch is not success for a newly requested generate stage.
        scenarios=[('old_success',{'snapshot_at':'2000-01-01T00:00:00+00:00'},['fetch'],False),
                   ('different_stages',{},['generate'],False),
                   ('failed',{},['fetch'],False),
                   ('unknown',{'workflow_status':'partial_success'},['fetch'],False),
                   ('worker_failed',{},['fetch'],True)]
        for name,changes,stages,failed in scenarios:
            with test.subTest(batch_boundary=name):
                write_json(job/'reports/production_summary_v3.json',{**summary,**changes})
                scenario_state=deepcopy(state)
                if name=='failed':scenario_state['stages']['fetch']['status']='failed'
                if name=='unknown':
                    scenario_state['tasks']={
                        'fetch:unknown':{'logical_task_id':'fetch:unknown','owner_stage':'fetch','status':'remote_unknown','request_outcome':'unknown'},
                        'fetch:retryable':{'logical_task_id':'fetch:retryable','owner_stage':'fetch','status':'retryable','updated_at':utc_now()},
                    }
                write_json(job/'job_state.json',scenario_state)
                if failed:write_json(job/'reports/batch_failure.json',{'lease':row['lease'],'error':'Fixture worker failed'})
                changed={**row,'spec':json.dumps({**spec,'stages':stages})}
                with patch.object(ledger,'complete') as complete,patch.object(batch,'review_revision',return_value='fixture'):
                    batch._settle(ledger,changed)
                    test.assertEqual('exception',complete.call_args.kwargs['state'])
        (job/'reports/batch_failure.json').unlink()
        # An unrelated copy failure must not turn a completed image-only run into an exception.
        partial={**summary,'snapshot_at':utc_now(),'workflow_status':'partial_success','stage_times':{'fetch':1}}
        partial['run_environment']['stages']=['fetch']
        partial_state={**state,'status':'partial_success','stages':{
            'fetch':{'status':'success'},'copy':{'status':'partial_success'}},
            'tasks':{'copy:old':{'logical_task_id':'copy:old','owner_stage':'copy','status':'retryable','error':'legacy copy validation'}}}
        write_json(job/'reports/production_summary_v3.json',partial)
        write_json(job/'job_state.json',partial_state)
        batch._settle(ledger,row)
        test.assertEqual('completed',ledger.rows()[0]['state'])
        test.assertEqual('',ledger.rows()[0]['package'])
        test.assertIsNone(ledger.claim(ttl=60),'Completed partial runs must not be automatically repeated')
        # A current successful generate-only run also completes without pretending delivery.
        generated=deepcopy(partial);generated.update(snapshot_at=utc_now(),stage_times={'generate':1},
            completed_through_stage='generate',planned_image_completion_status='success')
        generated['run_environment']['stages']=['generate']
        write_json(job/'reports/production_summary_v3.json',generated)
        write_json(job/'job_state.json',{**state,'stages':{'generate':{'status':'success'}}})
        with patch.object(ledger,'complete') as complete:
            batch._settle(ledger,{**row,'spec':json.dumps({**spec,'stages':['generate']})})
            test.assertEqual('completed',complete.call_args.kwargs['state'])
        from core.image_generation import generation_scope
        selection=generation_scope([{'child':selected[0],'role':'main','task_fingerprint':'a'*64}])
        generated.update(planned_image_completion_status='incomplete',generation_invocation={**selection,
            'attempt_id':'current','requested_count':1,'completed_count':1,'blocked_count':0,'failed_count':0,'status':'success'})
        write_json(job/'job_state.json',{**state,'generation_execution_scope':selection,'stages':{'generate':{'status':'success','attempt_id':'current'}},
            'tasks':{'other':{'owner_stage':'generate','status':'blocked','attempt_id':'older','error':'unselected gallery role'}}})
        for attempt,error,expected in [('current','','completed'),('older','','exception'),('current','finalization failed','exception')]:
            generated['generation_invocation']['attempt_id']=attempt;generated['error']=error
            write_json(job/'reports/production_summary_v3.json',generated)
            with patch.object(ledger,'complete') as complete:
                batch._settle(ledger,{**row,'spec':json.dumps({**spec,'stages':['generate']})})
                test.assertEqual(expected,complete.call_args.kwargs['state'])
        test.assertEqual(0,ledger.cost()['admitted_requests'])

        original=json.loads(row['spec'])
        full={**spec,'purpose':'family_production','child_ids':[]}
        duplicate=batch.create_batch(ledger.path,{'policy':policy,'jobs':[full]}).enrollment_results[0]
        test.assertEqual('rejected',duplicate['status'])
        test.assertIn(row['id'],duplicate['error'])
        for revised in ({**original,'purpose':'family_production','child_ids':[]},{**original,'child_ids':children}):
            with test.assertRaisesRegex(ValueError,'登记子体固定'):
                ledger.revise_order(row['id'],spec=revised,expected_spec=identity(original),decision_id='change-scope',reason='fixture')

        image={key:spec[key] for key in ('seed_asin','category','config_path')}
        image.update(purpose='image_test')
        for stage in ('copy','publish','template'):
            with test.assertRaisesRegex(ValueError,'图片测试只运行'):
                batch.create_batch(ledger.path,{'policy':policy,'jobs':[{**image,'stages':['fetch',stage]}]})
        ledger=batch.create_batch(ledger.path,{'policy':policy,'jobs':[image,{**full,'seed_asin':full_members[0]}]})
        test.assertEqual(['accepted','accepted'],[item['status'] for item in ledger.enrollment_results])
        image_row=ledger.claim(ttl=60);calls.clear();stages=[]
        test.assertNotEqual(row['id'],image_row['id'])
        test.assertNotEqual(row['path'],image_row['path'])
        real_stage=production._run_stage
        def isolated_image_stage(stage, *, request, attempt_id):
            stages.append(stage)
            test.assertFalse(request.production or request.upload or request.write_excel)
            if stage=='fetch':return real_stage(stage,request=request,attempt_id=attempt_id)
            if stage=='download':write_json(request.job_dir/'images/download_manifest_v2.json',{'rows':[]})
            if stage=='classify':(request.job_dir/'reports/final_source_intents_v2.jsonl').touch()
            if stage=='brief':write_json(request.job_dir/'reports'/IMAGE_PROMPT_ARTIFACT,{})
            if stage=='generate':write_json(request.job_dir/'reports/imagegen_results_v3.json',{'tasks':[]})
            return {}  # External image-stage work is covered by the offline image handoff fixtures.
        with patch.dict('os.environ',{},clear=False),patch.object(apify,'ApifyClient',return_value=Client()), \
             patch.object(production,'_run_stage',side_effect=isolated_image_stage):
            batch._worker(str(ledger.path),image_row['id'],image_row['lease'])
        test.assertEqual(['fetch','download','classify','brief','generate'],stages)
        test.assertEqual(children[:1],calls)
        test.assertEqual('debug',read_run_scope(image_row['path'])['mode'])
        with test.assertRaises(RunScopeError):ensure_run_scope(job_dir=image_row['path'],production=True,child_ids=(children[0],))
        batch._settle(ledger,image_row)
        image_view=batch_console.evidence(ledger,image_row['id'])
        test.assertEqual(('image_test','exception',{}),(image_view['task_type'],image_view['state'],image_view['preflight']))
        # A scoped last image can arrive after the old full-order summary.
        from core.publish import export_family_folder
        from core.product_family import read_product_family
        from core.status import logical_task_id
        job_path=Path(image_row['path'])
        folder=export_family_folder(job_path,read_product_family(job_path,source_snapshot=True)['family'])
        export=job_path/'Fianl_pics'/folder/children[0]/'main.png'
        export.parent.mkdir(parents=True,exist_ok=True);export.write_bytes(b'current frozen image')
        digest=file_sha256(export)
        candidate={'child':children[0],'role':'main','local_path':'images/generated/main.png',
                   'candidate_sha256':digest,'final_decision':'approved'}
        full={'status':'success','rows':[candidate],'production_task_completion':{
            'status':'success','frozen_inventory_complete':True,'full_image_delivery_complete':True}}
        state_path=job_path/'job_state.json';current=read_json(state_path)
        current['tasks'][logical_task_id('generate',child=children[0],role='main')]={
            'status':'success','candidate_sha256':digest,'local_delivery_path':str(export)}
        write_json(state_path,current)
        with patch('core.release_manifest.build_release_manifest',return_value=full),patch.object(ledger,'complete') as done:
            batch._settle(ledger,image_row)
            test.assertEqual('completed',done.call_args.kwargs['state'])
            pending=dict(full['production_task_completion'],frozen_inventory_complete=False,full_image_delivery_complete=False,
                         unformed_planned_slots=[{'child':children[1],'role':'size'}])
            with patch('core.release_manifest.build_release_manifest',return_value={**full,'production_task_completion':pending}):
                batch._settle(ledger,image_row)
            test.assertIn('图位 1/2，原图实发',done.call_args.kwargs['reason'])
            test.assertIn(children[1]+'/size 未形成',done.call_args.kwargs['reason'])
            export.unlink()
            batch._settle(ledger,image_row)
            test.assertNotEqual('completed',done.call_args.kwargs['state'])
        denied=batch_console.apply_action(ledger,{'action':'publication_refresh','id':image_row['id'],'decision_id':'image-test-publish',
            'expected_snapshot':image_view['snapshot'],'reason':'fixture'})
        test.assertEqual('rejected',denied['status'])
        test.assertIn('只交付本地成图',denied['error'])

        # A delivered gallery can still own a single pending planning revision.
        from threading import Event
        from core.planning_identity import journal_scope
        from core.planning_journal import PlanningJournal,journal_path
        from core.release_manifest import RELEASE_ARTIFACT
        child=children[0];key=image_row['id'];decision='change-framing'
        book=PlanningJournal(journal_path(job_path,child),child=child,scope_key=journal_scope(job_path,child))
        trace=job_path/'reports'/'pending-framing';trace.mkdir()
        original=book.reserve('tool_calls',context={'roles':['main'],'provider':'fixture','trace':trace.relative_to(job_path).as_posix()})
        book.physical(original,1);book.settle(original)
        export.write_bytes(b'current frozen image');write_json(job_path/'reports'/RELEASE_ARTIFACT,full)
        note={'authority':'planning','child':child,'role':'main','reason':'Reframe the same product'}
        ledger.begin_action(key,decision,note);ledger.queue_revision(key,decision,note)
        worker=ledger.claim(ttl=60,key=key)
        ledger.revision_execution(key,worker['lease'],decision,waiting={'evidence':'original','reason':'Original planning request awaits reconciliation: '+original})
        with patch('core.release_manifest.build_release_manifest',return_value=full):
            batch._settle(ledger,worker)
        def current():return next(r for r in ledger.rows() if r['id']==key)
        test.assertEqual('completed',current()['state'])
        batch._poll_source_receipts(ledger,[current()],Event())
        test.assertIsNone(ledger.claim(ttl=60,key=key))
        body=trace/'raw_response.txt';body.write_text('{"decisions":[]}',encoding='utf-8')
        book.settle(original,result_path=body.relative_to(job_path).as_posix(),result_sha256=file_sha256(body))
        batch._poll_source_receipts(ledger,[current()],Event())
        intent,=ledger.revision_intents(key)
        test.assertEqual((decision,original,'queued'),(intent['decision_id'],intent['original_arrival']['request_id'],intent['outcome']))
        test.assertEqual(1,book.read()['requests'][original]['physical_count'])
        worker=ledger.claim(ttl=60,key=key)
        ledger.revision_execution(key,worker['lease'],decision,completed=True)
        with patch('core.release_manifest.build_release_manifest',return_value=full):
            batch._settle(ledger,worker)
        test.assertEqual(('completed',digest),(current()['state'],file_sha256(export)))

        full_row=ledger.claim(ttl=60);calls.clear()
        with patch.dict('os.environ',{},clear=False),patch.object(apify,'ApifyClient',return_value=Client()):
            batch._worker(str(ledger.path),full_row['id'],full_row['lease'])
        test.assertCountEqual(full_members,calls)
        scope=read_run_scope(full_row['path'])
        test.assertCountEqual(full_members,scope['selected_children'])
        test.assertTrue(scope['family_complete_required'])
        test.assertEqual(0,ledger.cost()['admitted_requests'])


def verify_delivery_contract(test):
    # Archive boundary fixture, explicitly NOT image/workbook quality acceptance.
    from core.delivery_package import commit_delivery,current_delivery,archive_delivery,verify_delivery
    from core.service_response import perform_request
    from core.io import write_csv
    from core.status import input_revision_id
    import shutil
    with TemporaryDirectory() as tmp:
        job=Path(tmp)/'job';job.mkdir()
        config=job/'fixture.env';config.write_text('FIXTURE=yes\n')
        policy={'minimum_validity_seconds':3600,'verification_max_age_seconds':60,
            'retained_until':'2099-01-01T00:00:00+00:00','source':'Synthetic retention contract'}
        write_json(job/'job.json',{'category_id':'bathroom_cabinet','config_path':str(config),'publication_policy':policy})
        for folder in ('template','reports','images','source'):(job/folder).mkdir()
        write_json(job/'reports/copy_v1.json',{'fixture':True})
        raw=job/'source/apify_raw/US/B1.json';write_json(raw,{'asin':'B1','fixture':'same-child original attributes'})
        write_json(job/'source/product_family_v3.json',{'family':{'marketplace':'US'},
            'source':{'raw_sha256':{'B1':file_sha256(raw)},'raw_dir':'jobs/job/source/apify_raw/US'}})
        write_json(job/'template/listing_data.json',{'fixture':True})
        (job/'template/listing.xlsm').write_bytes(b'synthetic workbook boundary fixture')
        write_json(job/'template/plan.json',{'output_path':str(job/'template/listing.xlsm'),'audit':[]})
        from tests.audit_delivery_fixture import provider_candidate_fixture
        from core.candidate_state import current_candidate
        task,manifest,receipt=provider_candidate_fixture(job)
        candidate=current_candidate(job,task,required=True);image=job/manifest['candidate_path']
        from copy import deepcopy
        from core.image_tasks import _task_fingerprint
        from core.candidate_state import CandidateStateError
        changed=deepcopy(task);changed['image_direction']['visual_goal']+=' A changed presentation request.'
        changed['task_fingerprint']=changed['input_revision_id']=_task_fingerprint(changed)
        with test.assertRaisesRegex(CandidateStateError,'stored|Stored'):
            current_candidate(job,changed)
        extra,extra_manifest,_=provider_candidate_fixture(job,'scene_02')
        extra_candidate=current_candidate(job,extra,required=True)
        from core.image_task_inputs import release_candidate_fingerprint
        from core.release_manifest import RELEASE_ARTIFACT
        release={'status':'success','production_task_completion':{'status':'success'},'source_inventory_coverage':{'status':'success'},
            'required_role_counts':{'main':1},'required_role_policy_id':'fixture-roles','children':{'B1':{'status':'success'}},
            'rows':[{'child':'B1','role':'main','role_prefix':'main','required_slot':True,'final_decision':'approved','local_path':str(image),'candidate_sha256':file_sha256(image),'release_candidate_fingerprint':release_candidate_fingerprint(task,candidate)}]}
        release['rows'].append({'child':'B1','role':'scene_02','role_prefix':'scene','required_slot':False,
            'release_candidate_fingerprint':release_candidate_fingerprint(extra,extra_candidate),
            'final_decision':'approved','candidate_sha256':extra_candidate['candidate_sha256'],'local_path':extra_candidate['candidate_path']})
        write_json(job/'reports'/RELEASE_ARTIFACT,release)
        from tests.audit_delivery_fixture import record_public_get,successful_get
        url={'child':'B1','role':'main','candidate_sha256':file_sha256(image),'object_key':'image.png','url':'https://fixture.invalid/image.png'}
        record_public_get(job,url,policy)
        write_csv(job/'images/_r2_image_urls.csv',[url],list(url))
        with patch('core.release_manifest.build_release_manifest',return_value=release), \
             patch('core.template_contract.template_plan_current',return_value=True), \
             patch('core.image_tasks.read_image_tasks',return_value={'tasks':[task,extra]}), \
             patch('core.production_batch.production_revision',side_effect=AssertionError('Archive is not a whole-repo revision')):
            result=commit_delivery(job,None)
            test.assertIn('images/B1/scene_02.png',result['files'])
            test.assertIn('evidence/B1/main/image-receipt.json',result['files'])
            test.assertEqual('listing_ready',result['context']['delivery']['completion'])
            from unittest.mock import Mock
            from core.production_batch import _settle
            ledger = Mock()
            order = {'path': str(job), 'spec': '{"purpose":"family_production"}'}
            _settle(ledger, order)
            ledger.complete.assert_called_once_with(order, state='delivered', package=result['revision'])
            import json
            facts=job/'source/product_family_v3.json'
            original=facts.read_bytes()
            facts.write_text(json.dumps(read_json(facts),indent=4),encoding='utf8')
            test.assertEqual(result['revision'],current_delivery(job)['revision'])
            facts.write_text(json.dumps({**read_json(facts),'new_fact':1}),encoding='utf8')
            with test.assertRaisesRegex(ValueError,'Current source differs'):current_delivery(job)
            facts.write_bytes(original)
            with patch.dict(release['rows'][0],release_candidate_fingerprint='changed-current-binding'):
                with test.assertRaisesRegex(ValueError,'revalidation'):current_delivery(job)
                test.assertEqual(result['revision'],archive_delivery(job)['revision'])
            test.assertEqual(['main'],[r['role'] for r in result['context']['delivery']['required_urls']])
            release['required_role_counts']['scene']=1
            with test.assertRaisesRegex(ValueError,'Required publication'):commit_delivery(job,None)
            del release['required_role_counts']['scene']
            test.assertEqual(result['revision'],commit_delivery(job,None)['revision'])
            config.write_text('FIXTURE=rotated credential\n')
            test.assertEqual(result['revision'],current_delivery(job)['revision'])
            archive_hash=file_sha256(Path(result['download_path']))
            record_public_get(job,url,policy);write_csv(job/'images/_r2_image_urls.csv',[url],list(url))
            test.assertEqual(result['revision'],commit_delivery(job,None)['revision'],
                'Refreshing the same URL verification must not duplicate an image archive')
            test.assertEqual(archive_hash,file_sha256(Path(result['download_path'])))
            changed={**url,'upload_sha256':'foreign-bytes','verified_sha256':'foreign-bytes'}
            write_csv(job/'images/_r2_image_urls.csv',[changed],list(changed))
            with test.assertRaisesRegex(ValueError,'binding changed'):current_delivery(job)
            write_csv(job/'images/_r2_image_urls.csv',[url],list(url))
            with patch('core.publish.time.time',return_value=time.time()+120):
                with test.assertRaisesRegex(ValueError,'expired'):current_delivery(job)
                test.assertEqual(result['revision'],archive_delivery(job)['revision'])
                from core.delivery_package import refresh_archived_urls
                with patch('core.publish.load_job',return_value={'publication_policy':policy}),patch('core.publish.published_url_accessible',side_effect=successful_get) as get,patch('core.batch_ledger.admit_paid_request'):
                    test.assertEqual(result['revision'],refresh_archived_urls(job,result['revision'])['revision'])
                    test.assertEqual(result['revision'],current_delivery(job)['revision'])
                    test.assertEqual(1,get.call_count)
                    for damaged in ([],[url,url]):
                        write_csv(job/'images/_r2_image_urls.csv',damaged,list(url))
                        with test.assertRaises(ValueError):current_delivery(job)
                        test.assertEqual(result['revision'],refresh_archived_urls(job,result['revision'])['revision'])
                        test.assertEqual(result['revision'],current_delivery(job)['revision'])
                    test.assertEqual(3,get.call_count)
                test.assertEqual(archive_hash,file_sha256(Path(result['download_path'])))
            write_csv(job/'images/_r2_image_urls.csv',[url],list(url))
            write_json(job/'reports/copy_v1.json',{'fixture':'changed'})
            with patch('core.delivery_package.os.replace',side_effect=OSError('crash before commit')):
                with test.assertRaises(OSError):commit_delivery(job,None)
            test.assertEqual([],list((job/'delivery').glob('.pending-*')))
            with test.assertRaisesRegex(ValueError,'source differs'):current_delivery(job)
            from core.io import replace_file_with_retries
            pointer=job/'delivery/current.json';old_pointer=pointer.read_bytes()
            def interrupt_pointer(source,target,**kwargs):
                if Path(target)==pointer:raise OSError('Crash after complete directory, before current pointer')
                return replace_file_with_retries(source,target,**kwargs)
            with patch('core.io.replace_file_with_retries',side_effect=interrupt_pointer):
                with test.assertRaises(OSError):commit_delivery(job,None)
            test.assertEqual(old_pointer,pointer.read_bytes())
            repaired=commit_delivery(job,None)
            test.assertNotEqual(result['revision'],repaired['revision'])
            test.assertEqual(repaired['revision'],current_delivery(job)['revision'])
            test.assertEqual(repaired['revision'],commit_delivery(job,None)['revision'])
            old_revision=repaired['revision']
            def update_workbook(request,stages):
                test.assertEqual(['template'],stages)
                return {'delivery_status':commit_delivery(job,request.plugin)['context']['delivery']['completion']}
            with patch('core.template_contract.TEMPLATE_INPUT_POLICY_VERSION','next-workbook-policy'), \
                 patch('core.production._run_job_locked',side_effect=update_workbook), \
                 patch('core.publish.published_url_accessible',side_effect=AssertionError('Fresh URL read again')):
                repaired=refresh_archived_urls(job,old_revision)
                test.assertNotEqual(old_revision,repaired['revision'])
                test.assertEqual(repaired['revision'],current_delivery(job)['revision'])
                test.assertEqual(old_revision,archive_delivery(job,old_revision)['revision'])
            moved=Path(tmp)/'independent-archive';shutil.copytree(result['directory'],moved)
            config.unlink();(job/'job.json').unlink()
            test.assertEqual(result['revision'],verify_delivery(moved)['revision'])
            from zipfile import ZipFile
            with ZipFile(result['download_path']) as bundle:
                test.assertIn('evidence/source/B1.json',bundle.namelist())
                test.assertIn('evidence/B1/main/original-edit-prompt.txt',bundle.namelist())
                test.assertNotIn(b'must-not-leak',b''.join(bundle.read(n) for n in bundle.namelist() if n.endswith('.json')))
            Path(repaired['download_path']).write_bytes(b'tampered zip')
            with test.assertRaisesRegex(ValueError,'archive changed'):archive_delivery(job)
