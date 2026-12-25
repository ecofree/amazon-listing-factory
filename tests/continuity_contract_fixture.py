"""Continuity contracts; synthetic credentials and temporary jobs only, never paid calls."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from contextlib import closing
import json
from tests.continuity_flow_fixture import verify_partial_scope, verify_download_recheck


def verify_routes(test):
    from core import api_registry, model_router
    primary={'name':'primary','family':'gemini','scope':'visual_planning','protocol':'openai',
        'base_url':'https://fixture.invalid/v1','model':'fixture-model','api_key':'synthetic',
        'capabilities':['vision_input','json_output','visual_planning']}
    broken={**primary,'name':'bad-backup','model':''}
    with patch.dict('os.environ',{'AMAZON_FACTORY_API_REGISTRY':json.dumps({'providers':[primary,broken]})}):
        with test.subTest('bad backup is reported but does not veto primary'):
            test.assertTrue(api_registry.validate_registry()[0])
            test.assertFalse(model_router.validate_routes(required_scopes=('visual_planning',))[0])
            test.assertEqual(['primary'],[c['name'] for c in model_router.clients_for_scope('visual_planning')])
    malformed={**primary,'name':'bad-profile','protocol_profile':{'response_format':'made-up-wire-format'}}
    with patch.dict('os.environ',{'AMAZON_FACTORY_API_REGISTRY':json.dumps({'providers':[primary,malformed]})}):
        test.assertFalse(model_router.validate_routes(required_scopes=('visual_planning',))[0])
        test.assertEqual(['primary'],[c['name'] for c in model_router.clients_for_scope('visual_planning')])
    with patch.dict('os.environ',{'AMAZON_FACTORY_API_REGISTRY':json.dumps({'providers':[broken,{**primary,'enabled':False}]})}):
        test.assertTrue(model_router.validate_routes(required_scopes=('visual_planning',))[0])


def verify_admission(test):
    from core.job import create_job
    from core.plugin import load_plugin
    from core.production import JobRunRequest,_assert_production_entry_requirements,ProductionPipelineError
    with TemporaryDirectory() as tmp:
        plugin=load_plugin('bathroom_cabinet')
        job=create_job(plugin=plugin,seed_asin='B000000001',brand='Fixture',sku_prefix='FIX',out_root=tmp)
        with test.subTest('explicit progressive policy defers only future dependencies'):
            request=JobRunRequest(job_dir=job,plugin=plugin,production=True,execution_policy='progressive')
            _assert_production_entry_requirements(request,['fetch','copy','generate','publish','template'])
        with test.subTest('strict delivery still reports unresolved business inputs'):
            request=JobRunRequest(job_dir=job,plugin=plugin,production=True,execution_policy='strict')
            with test.assertRaises(ProductionPipelineError):
                _assert_production_entry_requirements(request,['template'])


def verify_export_versions(test):
    from core.publish import _commit_export
    from core.io import file_sha256
    import hashlib
    with TemporaryDirectory() as tmp:
        job=Path(tmp)/'job';job.mkdir();target=Path(tmp)/'export'/'main.png'
        sha=lambda b:hashlib.sha256(b).hexdigest()
        _commit_export(b'one',target,sha(b'one'),owner=job)
        _commit_export(b'two',target,sha(b'two'),owner=job)
        test.assertEqual(sha(b'two'),file_sha256(target))
        _commit_export(b'two',target,sha(b'two'),owner=job)
        test.assertTrue(any(p.is_file() and p.read_bytes()==b'one' for p in (job/'reports/delivery_exports').rglob('*.before')))
        target.write_bytes(b'external-writer')
        with test.assertRaises(ValueError):_commit_export(b'three',target,sha(b'three'),owner=job)
        test.assertEqual(b'external-writer',target.read_bytes())
        race=Path(tmp)/'export'/'race.png';_commit_export(b'old',race,sha(b'old'),owner=job)
        import os
        rename=os.rename
        def concurrent_writer(source,destination):
            if Path(source)==race:race.write_bytes(b'concurrent-foreign-bytes')
            return rename(source,destination)
        with patch('core.publish.os.rename',side_effect=concurrent_writer),test.assertRaises(ValueError):
            _commit_export(b'new',race,sha(b'new'),owner=job)
        test.assertEqual(b'concurrent-foreign-bytes',race.read_bytes())
        from core import io
        install=io.install_file_exclusively
        for existing in (False,True):
            race=target.with_name(f'identical-{existing}.png')
            if existing:_commit_export(b'old',race,sha(b'old'),owner=job)
            def same_bytes_write(src,dst):
                Path(dst).write_bytes(b'same')
                install(src,dst)
            with patch.object(io,'install_file_exclusively',side_effect=same_bytes_write):
                _commit_export(b'same',race,sha(b'same'),owner=job)
            _commit_export(b'same',race,sha(b'same'),owner=job)
            with test.assertRaises(ValueError):_commit_export(b'other',race,sha(b'other'),owner=job)
            test.assertEqual(b'same',race.read_bytes())


def verify_batch_queue_fairness(test):
    """Eligible retries keep admission-age order without blocking not-yet-due work."""
    import time
    from core.batch_ledger import BatchLedger
    with TemporaryDirectory() as tmp:
        root=Path(tmp);ledger=BatchLedger(root/'ledger.sqlite')
        ledger.create(policy={'workers':1},source_revision='fixture')
        first=ledger.enqueue({'seed_asin':'B000000001','seller_id':'seller-a'},root/'jobs'/'first')
        ledger.initialized(first['id'])
        second=ledger.enqueue({'seed_asin':'B000000002','seller_id':'seller-a'},root/'jobs'/'second')
        ledger.initialized(second['id'])
        with ledger.transaction() as db:
            db.execute("UPDATE jobs SET state='retry',due=? WHERE id=?",(time.time()+30,first['id']))
        claimed=ledger.claim(ttl=60)
        test.assertEqual(second['id'],claimed['id'],'A future retry must not block an eligible new order')
        ledger.complete(claimed,state='completed')
        third=ledger.enqueue({'seed_asin':'B000000003','seller_id':'seller-a'},root/'jobs'/'third')
        ledger.initialized(third['id'])
        with ledger.transaction() as db:
            db.execute("UPDATE jobs SET due=? WHERE id=?",(time.time()-1,first['id']))
        claimed=ledger.claim(ttl=60)
        test.assertEqual(first['id'],claimed['id'],'An older retry must not starve behind later new orders')


def verify_terminal_image_receipts_do_not_hold_resource_leases(test):
    from core import image_resources
    with TemporaryDirectory() as tmp:
        directory=Path(tmp)/'binding';directory.mkdir()
        receipt=directory/'attempt.json'
        image_resources.write_json(receipt,{'schema':image_resources.RESPONSE_SCHEMA,'binding':directory.name,'status':'finalized'})
        (directory/'attempt.bin').write_bytes(b'native-image')
        (directory/'attempt.http').write_bytes(b'provider-envelope')
        test.assertEqual(0,image_resources._pending_response_bytes(directory),
                         'Finalized bytes are immutable audit archives, not in-flight reservations')
        image_resources.write_json(receipt,{'schema':image_resources.RESPONSE_SCHEMA,'binding':directory.name,'status':'received'})
        expected=len(b'native-image')+len(b'provider-envelope')
        test.assertEqual(expected,image_resources._pending_response_bytes(directory),
                         'Unfinalized response bytes must remain reserved')


def verify_provider_cooldown_wakeup(test):
    from core.production_batch import review_revision
    from core.io import write_json
    provider={'name':'fixture-image','family':'image_generation','scope':'image_generation',
        'model':'gpt-image-2','api_type':'openai_images_edit',
        'url':'https://fixture.invalid/v1/images/edits','key_env':'CXK_FIXED_API_KEY',
        'capabilities':['image_edit','reference_image','square_output']}
    with TemporaryDirectory() as tmp:
        job=Path(tmp);(job/'reports').mkdir()
        write_json(job/'job.json',{'config_path':''})
        write_json(job/'job_state.json',{'tasks':{'generate:B000000001/main':{
            'status':'retryable','owner_stage':'generate','reason_code':'provider_circuit_open',
            'remote_request_allowed':True,
        }}})
        health_path=job/'model_health.json'
        write_json(health_path,{'entries':{
            'image_generation|fixture_image|gpt-image-2':{
                'configuration_revision':'fixture-revision','last_status':'timeout_failure',
                'last_updated':'2026-11-13T00:00:00Z',
            },
            'image_generation|old_backup|gpt-image-2':{'last_status':'timeout_failure'},
        }})
        retired = dict(provider, name='old_backup', key_env='MODEL_SHARE_FIXED_API_KEY')
        env={'AMAZON_FACTORY_API_REGISTRY':json.dumps({'providers':[provider, retired]}),'CXK_FIXED_API_KEY':'synthetic'}
        with (
            patch('core.io.environment_values',return_value=env),
            patch('core.model_call_health.model_call_health_ledger_path',return_value=health_path),
            patch('core.model_call_health.model_provider_cooldown_active',side_effect=[True,False]),
        ):
            active_revision=review_revision(job)
            recovered_revision=review_revision(job)
        test.assertNotEqual(active_revision,recovered_revision,
            'A provider cooldown expiring must wake the original retryable order without a config change')
        child='B000000001'
        key='brief:'+child+':design_kit'
        write_json(job/'job_state.json',{'tasks':{key:dict(logical_task_id=key, owner_stage='brief',
            status='retryable', reason_code='provider_cooldown', request_outcome='not_sent')}})
        plan=dict(name='fixture-sol',family='openai_vision',scope='visual_planning',protocol='openai',
                  url='https://fixture.invalid/v1',model='sol',capabilities=['vision_input','json_output','visual_planning'])
        write_json(health_path,{'entries':{'visual_planning|fixture_sol|sol':{'last_status':'timeout_failure'}}})
        target=dict(authority='planning_receipt',child=child,role='',roles=[])
        with (patch('core.io.environment_values', return_value={'AMAZON_FACTORY_API_REGISTRY':json.dumps({'providers':[plan]})}),
              patch('core.model_call_health.model_call_health_ledger_path', return_value=health_path),
              patch('core.model_call_health.model_provider_cooldown_active', side_effect=[True,False])):
            test.assertNotEqual(review_revision(job,target=target),review_revision(job,target=target))


def verify_dispatcher_multi_order_isolation(test):
    """Run the real dispatcher with real child processes and synthetic worker commands."""
    import sqlite3
    import sys
    import time
    from core.batch_ledger import BatchLedger
    from core import production_batch
    with TemporaryDirectory() as tmp:
        root=Path(tmp);ledger=BatchLedger(root/'batch.sqlite')
        ledger.create(policy={'workers':3,'job_timeout_seconds':60,
            'max_attempts':2},source_revision='synthetic-dispatcher-fixture')
        rows=[]
        for number in range(12):
            job=root/'jobs'/f'job-{number}';(job/'reports').mkdir(parents=True)
            spec={'seed_asin':f'B{number+1:09d}','seller_id':'synthetic-dispatcher',
                'category':'bed_frame','purpose':'production','production':True,
                'execution_policy':'progressive','config_path':'','limit':0}
            row=ledger.enqueue(spec,job);ledger.initialized(row['id']);rows.append(row)
        first=ledger.claim(ttl=30);test.assertEqual(rows[0]['id'],first['id'])
        ledger.complete(first,state='retry',reason='synthetic prior attempt',due=time.time()-1)
        failed_ids={rows[2]['id']:'synthetic copy-stage worker failure',
                    rows[8]['id']:'synthetic image-stage worker failure'}
        stats=root/'worker-stats.sqlite'
        with closing(sqlite3.connect(stats)) as db,db:
            db.execute('CREATE TABLE stats(active INTEGER NOT NULL, peak INTEGER NOT NULL)')
            db.execute('INSERT INTO stats VALUES(0,0)')
        # The first arrivals must overlap even if the next interpreter starts slowly.
        worker_code="""import sqlite3, sys, time
from pathlib import Path
db, marker, exit_code = sys.argv[1:4]
connection = sqlite3.connect(db, timeout=10)
with connection:
    connection.execute('UPDATE stats SET active=active+1, peak=MAX(peak,active+1)')
deadline = time.monotonic() + 10
while connection.execute('SELECT peak FROM stats').fetchone()[0] < 3:
    if time.monotonic() >= deadline:
        raise TimeoutError('Three worker slots never overlapped')
    time.sleep(.02)
with connection:
    connection.execute('UPDATE stats SET active=active-1')
connection.close()
Path(marker).write_text('worker-ran', encoding='utf-8')
raise SystemExit(int(exit_code))
"""
        launched=[]
        def command(_ledger,row):
            marker=Path(row['path'])/'reports'/'worker-started.txt'
            code=17 if row['id'] in failed_ids else 0
            launched.append(row['id'])
            return [sys.executable,'-B','-c',worker_code,str(stats),str(marker),str(code)]
        def settle(current_ledger,row,*,expired=False):
            if row['id'] in failed_ids:
                current_ledger.complete(row,state='exception',reason=failed_ids[row['id']],
                    review_revision='review:synthetic')
            else:
                current_ledger.complete(row,state='completed')
        with (
            patch.object(BatchLedger,'require_workspace'),
            patch.object(production_batch,'production_revision',return_value='synthetic-dispatcher-fixture'),
            patch.object(production_batch,'reconcile_operational_state'),
            patch.object(production_batch,'_worker_command',side_effect=command),
            patch.object(production_batch,'_settle',side_effect=settle),
            patch.object(production_batch,'review_revision',return_value='review:synthetic'),
        ):
            result=production_batch.run_batch(ledger.path,drain=True,poll_seconds=.05)
        states={row['id']:row['state'] for row in result['jobs']}
        with closing(sqlite3.connect(stats)) as db:
            active,peak=db.execute('SELECT active,peak FROM stats').fetchone()
        test.assertEqual(12,len(launched))
        test.assertEqual(12,len(set(launched)))
        test.assertEqual(rows[0]['id'],launched[0],'Oldest eligible retry must precede later admissions')
        test.assertEqual(3,peak,'Real child processes must use all three worker slots without exceeding the cap')
        test.assertEqual(0,active,'All real synthetic workers must exit before drain returns')
        test.assertEqual(2,sum(state=='exception' for state in states.values()))
        test.assertEqual(10,sum(state=='completed' for state in states.values()))
        for failed_id in failed_ids:
            test.assertEqual('exception',states[failed_id],'A failed worker must not stop unrelated orders')
        test.assertFalse(any(state in {'queued','running','retry'} for state in states.values()))
        for row in rows:
            test.assertTrue((Path(row['path'])/'reports'/'worker-started.txt').is_file())




def verify_initialization(test):
    from core import job as jobs
    from core.plugin import load_plugin
    with TemporaryDirectory() as tmp:
        original=jobs.write_json
        def interrupted(path,data):
            if Path(path).name=='job_state.json':raise OSError('Synthetic initialization interruption')
            return original(path,data)
        with patch.object(jobs,'write_json',side_effect=interrupted),test.assertRaises(OSError):
            jobs.create_job(plugin=load_plugin('bathroom_cabinet'),seed_asin='B000000001',brand='Fixture',sku_prefix='FIX',out_root=tmp,timestamp='reserved',initialization_key='frozen-spec')
        root=Path(tmp)/'B000000001_reserved'
        with test.assertRaises(ValueError):jobs.resume_job_initialization(root,expected_key='another-spec')
        jobs.resume_job_initialization(root,expected_key='frozen-spec')
        test.assertEqual('B000000001',jobs.load_job(root)['seed_asin'])
        before={p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file()}
        jobs.resume_job_initialization(root,expected_key='frozen-spec')
        test.assertEqual(before,{p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file()})


def verify_retry_grant(test):
    from core import service_response as service
    with TemporaryDirectory() as tmp:
        root=Path(tmp);owners=['copy:B000000001'];calls=[]
        def send():calls.append(1);return b'{"known":"malformed copy result"}'
        service.perform_request(root,owners,{'operation':'copy'},send)
        receipt=next(root.glob('*.json'))
        service.resolve_service_response(receipt,action='approve_received_retry',reason='Operator reviewed known reply')
        test.assertTrue(service.retry_authorized(root,owners))
        test.assertFalse(service.retry_authorized(root,['copy:B000000002']))
        service.perform_request(root,owners,{'operation':'copy'},send)
        test.assertFalse(service.retry_authorized(root,owners))
        service.perform_request(root,owners,{'operation':'copy'},send)
        test.assertEqual(2,len(calls))
        # A worker that died before the persisted submission checkpoint is
        # provably unsent and must not require manual unknown-request resolution.
        orphan_owners=['copy:B000000002']
        orphan=root/'000001-orphan-preparation.json'
        service.write_json(orphan,{'schema':service.SCHEMA,'id':orphan.stem,'sequence':1,'key':'orphan-key',
            'owners':orphan_owners,'status':'submitted','pid':-1,'process_start':0,
            'submitted_at':'2026-11-13T00:00:00+00:00','submission_stage':'preparation'})
        with patch.object(service,'_alive',return_value=False):
            test.assertTrue(service.retry_authorized(root,orphan_owners,include_known_unsent=True))
            recovered=service.perform_request(root,orphan_owners,{'operation':'orphan-recovered'},send)
        test.assertEqual(b'{"known":"malformed copy result"}',recovered)
        test.assertEqual(3,len(calls))


def verify_console_recovery(test):
    from core.batch_ledger import BatchLedger
    from core import batch_console as console
    for cut in ('before_result','before_ledger'):
        with TemporaryDirectory() as tmp:
            ledger=BatchLedger(Path(tmp)/'ledger.sqlite')
            ledger.create(policy={},source_revision='synthetic')
            body={'action':'pause','decision_id':'same-decision','reason':'Operator pause',
                  'expected_snapshot':console.status_snapshot(ledger)['workspace_revision']}
            interrupted=patch.object(console,'_finish_action',side_effect=KeyboardInterrupt()) if cut=='before_result' else patch.object(ledger,'finish_action',side_effect=KeyboardInterrupt())
            with interrupted,test.assertRaises(KeyboardInterrupt):console.apply_action(ledger,body)
            with patch.object(ledger,'pause',side_effect=AssertionError('Do not repeat committed owner action')):
                result=console.apply_action(ledger,body)
                test.assertIn(result['status'],{'pause','applied'})
                test.assertEqual(result,console.apply_action(ledger,body))
            with test.assertRaises(ValueError):console.apply_action(ledger,{**body,'reason':'Different decision content'})


def verify_batch_enrollment(test):
    from core.batch_ledger import BatchLedger, identity
    from core.job import listing_identity_fields
    from core.production_batch import create_batch
    with TemporaryDirectory() as tmp,patch.object(BatchLedger,'require_workspace',return_value=None):
        root=Path(tmp);config=root/'synthetic.env';config.write_text('COPY_AI_MODEL=fixture\n')
        spec={'seed_asin':'B000000001','brand':'Fixture','sku_prefix':'FIX','seller_id':'fixture','purpose':'family_production',
              'category':'bathroom_cabinet','config_path':str(config)}
        policy={'workers':1,'job_timeout_seconds':60,'max_attempts':1}
        bad={**spec,'seed_asin':'B000000002','quantity':'invalid'}
        manifest={'policy':policy,'jobs':[bad,spec,{**spec,'marketplace':' us '}]}
        ledger=create_batch(root/'ledger.sqlite',manifest)
        test.assertEqual(['rejected','accepted','reused'],[r['status'] for r in ledger.enrollment_results])
        test.assertEqual(1,len(ledger.rows()))
        again=create_batch(ledger.path,{'policy':policy,'jobs':[{**spec,'marketplace':'US'},{**bad,'quantity':'0'}]})
        test.assertEqual(['reused','accepted'],[r['status'] for r in again.enrollment_results])
        test.assertTrue(all(r['state']=='queued' for r in ledger.rows()))
        with test.assertRaises(ValueError):create_batch(root/'atomic.sqlite',{**manifest,'atomic':True})
        test.assertFalse((root/'atomic.sqlite').exists())
        # The legacy debug order keeps its record. Its erroneous listing claim cannot block a new formal order.
        new={**spec,'seed_asin':'B000000003'}
        old={**new, 'purpose':'production','production':False,'upload':False,'stages':['fetch']}
        legacy_id=identity(listing_identity_fields(old))
        old_listing={**spec,'seed_asin':'B000000004','purpose':'selected_production','child_ids':['B000000004'],
                     'config_semantics_sha256':json.loads(ledger.rows()[0]['spec'])['config_semantics_sha256']}
        old_listing_id=identity(listing_identity_fields(old_listing))
        with ledger.transaction() as db:
            for order_id,old_spec in ((legacy_id,old),(old_listing_id,old_listing)):
                db.execute('INSERT INTO jobs(id,spec,path,state) VALUES(?,?,?,?)',
                           (order_id,json.dumps(old_spec),str(root/order_id),'queued'))
                db.execute('INSERT INTO claims VALUES(?,?,?,?,?,?)',('asin','fixture','US',old_spec['seed_asin'],'standard',order_id))
        new_order=create_batch(ledger.path,{'policy':policy,'jobs':[new]}).enrollment_results[0]
        test.assertEqual('accepted',new_order['status'])
        test.assertNotEqual(legacy_id,new_order['id'])
        listing={**spec,'seed_asin':old_listing['seed_asin'],'purpose':'selected_production','child_ids':['B000000004']}
        existing=create_batch(ledger.path,{'policy':policy,'jobs':[listing]}).enrollment_results[0]
        test.assertEqual(('reused',old_listing_id),(existing['status'],existing['id']))
        history=root/old_listing_id/'reports'
        history.mkdir(parents=True)
        from core.io import write_json
        write_json(history.parent/'job.json',{'config_path':str(config)})
        receipt=history/'original-receipt.json';receipt.write_text('{"status":"unknown"}',encoding='utf-8')
        with ledger.transaction() as db:
            db.execute('INSERT INTO admissions VALUES(?,?,?,?,?,?,?,?)',
                       ('original-admission',old_listing_id,'image',0,0,str(receipt),None,None))
            db.execute('INSERT INTO claims VALUES(?,?,?,?,?,?)',('sku','fixture','US','FIX-OLD','',old_listing_id))
        ledger.pause(False)
        test.assertIsNone(ledger.claim(ttl=60,key=legacy_id))
        preserved=next(row for row in ledger.rows() if row['id']==legacy_id)
        test.assertEqual((old,'queued'),(json.loads(preserved['spec']),preserved['state']))
        active=ledger.claim(ttl=60,key=old_listing_id)
        family_listing={**spec,'seed_asin':listing['seed_asin']}
        reproduction={**family_listing,'reproduce_from':old_listing_id}
        refused=create_batch(ledger.path,{'policy':policy,'jobs':[reproduction]}).enrollment_results[0]
        test.assertEqual('rejected',refused['status'])
        ledger.complete(active,state='exception',reason='Old trial waiting')
        wrong=create_batch(ledger.path,{'policy':policy,'jobs':[{**reproduction,'seed_asin':'B000000009'}]}).enrollment_results[0]
        test.assertEqual('rejected',wrong['status'])
        fresh=create_batch(ledger.path,{'policy':policy,'jobs':[reproduction,reproduction,family_listing]}).enrollment_results
        test.assertEqual(['accepted','reused','reused'],[r['status'] for r in fresh])
        successor=fresh[0]['id']
        test.assertNotEqual(old_listing_id,successor)
        test.assertEqual({successor},{r['id'] for r in fresh})
        rows={r['id']:r for r in ledger.rows()}
        fresh_job=Path(rows[successor]['path'])
        new_spec=json.loads(rows[successor]['spec'])
        test.assertEqual('family_production',new_spec['purpose'])
        test.assertFalse(new_spec.get('child_ids'))
        test.assertEqual(old_listing,json.loads(rows[old_listing_id]['spec']))
        test.assertEqual('superseded',rows[old_listing_id]['state'])
        test.assertFalse((fresh_job/'reports/original-receipt.json').exists())
        test.assertEqual('{"status":"unknown"}',receipt.read_text(encoding='utf-8'))
        test.assertEqual('queued',rows[successor]['state'])
        test.assertIsNone(ledger.claim(ttl=60,key=old_listing_id))
        with ledger.transaction() as db:
            test.assertEqual(old_listing_id,db.execute("SELECT job FROM admissions WHERE id='original-admission'").fetchone()[0])
            test.assertEqual(successor,db.execute("SELECT owner FROM claims WHERE code='FIX-OLD'").fetchone()[0])
        test.assertEqual(1,ledger.cost()['admitted_requests'])

        image={k:v for k,v in spec.items() if k in {'seed_asin','config_path','category'}}
        image.update(purpose='image_test',freeze_id='1'*32)
        fresh=create_batch(ledger.path,{'policy':policy,'jobs':[image,image,{**image,'freeze_id':'2'*32}]}).enrollment_results
        test.assertEqual(['accepted','reused','accepted'],[r['status'] for r in fresh])
        test.assertNotEqual(fresh[0]['id'],fresh[2]['id'])
        test.assertNotEqual(next(r['path'] for r in ledger.rows() if r['id']==fresh[0]['id']),
                            next(r['path'] for r in ledger.rows() if r['id']==fresh[2]['id']))


        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        a={**image,'seed_asin':'B000000011','child_ids':['B000000011','B000000012']}
        b={**image,'seed_asin':'B000000021','child_ids':['B000000021','B000000022']}
        count=len(ledger.rows())
        for conflict in (a,{**b,'child_ids':[b['seed_asin'],a['child_ids'][1]]}):
            with test.assertRaisesRegex(ValueError,'第 2 行'):
                create_batch(ledger.path,{'jobs':[a,conflict]},fresh_freeze=True)
            test.assertEqual(count,len(ledger.rows()))
        barrier=Barrier(2)
        def freeze(i):
            barrier.wait()
            try:return create_batch(ledger.path,{'jobs':[dict(r,freeze_id=str(i)*32) for r in (a,b)]},fresh_freeze=True).enrollment_results
            except ValueError as exc:return str(exc)
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(freeze,(3,4)))
        test.assertEqual(1,sum(isinstance(r,list) for r in results))
        test.assertEqual(count+2,len(ledger.rows()))


def verify_copy_retry_owner(test):
    from core import copy_polish as cp
    from core.service_response import perform_request,resolve_service_response
    from tests.continuity_flow_fixture import fresh_family
    with fresh_family(count=1) as (job,plugin,family):
        from core.run_scope import ensure_run_scope
        ensure_run_scope(job_dir=job)
        def known_bad(**kw):
            perform_request(kw['receipt_root'],list(kw['request_owners']),{'operation':'synthetic-copy'},lambda:b'{"known":"invalid copy"}')
            raise cp.CopyWriterError('Known complete semantically rejected reply',retryable=False)
        env={'DEEPSEEK_API_KEY':'synthetic','COPY_AI_MODEL':'synthetic-copy','COPY_AI_BASE_URL':'https://fixture.invalid/v1'}
        with patch.object(cp,'load_template_env',return_value=env),patch.object(cp,'_rewrite_group',side_effect=known_bad) as writer:
            test.assertTrue(cp.run_copy_polish(job_dir=job,plugin=plugin)['failures'])
            receipt=next((job/'reports/copy_requests').glob('*.json'))
            resolve_service_response(receipt,action='approve_received_retry',reason='One explicit correction')
            test.assertTrue(cp.run_copy_polish(job_dir=job,plugin=plugin)['failures'])
            test.assertTrue(cp.run_copy_polish(job_dir=job,plugin=plugin)['failures'])
            test.assertEqual(2,writer.call_count)
    from core.copy_writer import CopyWriterConfig, _post_chat_completion
    from core.status import exception_recovery
    from dataclasses import replace
    from io import BytesIO
    from urllib.error import HTTPError
    for status, code in ((401,'invalid_api_key'), (429,'rate_limit_exceeded'), (502,'gateway_error')):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = CopyWriterConfig(enabled=True, model='fixture', timeout=5, base_url='https://fixture.invalid/v1',
                api_key='account-one', receipt_root=root, request_owners=('copy:B1',))
            body = json.dumps({'error':{'code':code}}).encode()
            error = HTTPError(config.base_url+'/chat/completions',status,'refusal',{'Retry-After':'300'},BytesIO(body))
            payload = {'messages':[{'role':'system','content':'test'},{'role':'user','content':'{}'}]}
            with patch('core.batch_ledger.admit_paid_request'), patch('urllib.request.urlopen',side_effect=error) as post:
                for _ in range(2):
                    with test.assertRaises(cp.CopyWriterError) as failure:_post_chat_completion(config,payload)
                test.assertEqual(1,post.call_count)
            _,state = exception_recovery(failure.exception,'copy')
            test.assertEqual('unknown' if status==502 else 'rejected',state['request_outcome'])
            if status!=502:test.assertEqual(body,next(root.glob('*.rejection')).read_bytes())
            if status==401:
                with patch('core.batch_ledger.admit_paid_request'), patch('urllib.request.urlopen',return_value=BytesIO(b'ok')) as restored:
                    test.assertEqual('ok',_post_chat_completion(replace(config,api_key='account-two'),payload))
                    test.assertEqual(1,restored.call_count)




def verify_configuration_identity(test):
    from core.production_batch import configuration_revision,review_revision,_connection_independent,_ui_execution_revision
    html='<style>p{color:red}</style><input name="gtin" value="false"><script>const intent=1;</script>'
    test.assertEqual(_ui_execution_revision(html),_ui_execution_revision(html.replace('red','blue')))
    test.assertNotEqual(_ui_execution_revision(html),_ui_execution_revision(html.replace('false','true')))
    test.assertNotEqual(_ui_execution_revision(html),_ui_execution_revision(html.replace('intent=1','intent=2')))
    from core.io import read_json,write_json
    from tests.continuity_flow_fixture import fresh_family
    with fresh_family(count=1) as (job,plugin,family):
        config=job/'fixture.env';config.write_text('COPY_AI_MODEL=fixture\nDEEPSEEK_API_KEY=synthetic-one\n')
        metadata=read_json(job/'job.json');metadata['config_path']=str(config);write_json(job/'job.json',metadata)
        before=configuration_revision(config);wake=review_revision(job)
        config.write_text('DEEPSEEK_API_KEY=synthetic-two\nCOPY_AI_MODEL=fixture\n')
        test.assertEqual(before,configuration_revision(config))
        test.assertEqual(wake,review_revision(job),'A credential rotation must not wake a job without a matching service failure')
        state=job/'job_state.json'
        write_json(state,{'tasks':{'copy:C':{'owner_stage':'copy','status':'retryable','error':'connection unavailable'}}})
        wake=review_revision(job)
        config.write_text('DEEPSEEK_API_KEY=synthetic-three\nCOPY_AI_MODEL=fixture\nUNRELATED_API_KEY=ignored\n')
        test.assertNotEqual(wake,review_revision(job),'Only the failed copy service depends on this credential')
        wake=review_revision(job)
        config.write_text('DEEPSEEK_API_KEY=synthetic-three\nCOPY_AI_MODEL=fixture\nUNRELATED_API_KEY=changed\n')
        test.assertEqual(wake,review_revision(job))
        config.write_text('DEEPSEEK_API_KEY=synthetic-three\nCOPY_AI_MODEL=another-model\n')
        test.assertNotEqual(before,configuration_revision(config))
        from core.batch_ledger import BatchLedger,identity
        from core.production_batch import order_configuration_hold
        ledger=BatchLedger(job.parent/'config-check.sqlite')
        ledger.create(policy={},source_revision='test')
        spec={'purpose':'image_test','seed_asin':'B000000001','child_ids':['B000000001'],'category':'bed_frame','config_path':str(config),
              'config_semantics_sha256':before,'freeze_id':'1'*32}
        stale=ledger.enqueue(spec,job);ledger.initialized(stale['id'])
        okay=job.parent/'okay';write_json(okay/'job.json',metadata)
        live=dict(spec,freeze_id='2'*32,config_semantics_sha256=configuration_revision(config))
        ready=ledger.enqueue(live,okay);ledger.initialized(ready['id'])
        test.assertIsNotNone(order_configuration_hold(spec,job))
        # An approved retirement covers exactly one pair of full config revisions.
        transition = {'retired_route_config_revisions': {before: configuration_revision(config)}}
        with patch('core.provider_policy.load_provider_policy', return_value=transition):
            test.assertIsNone(order_configuration_hold(spec, job))
            test.assertIsNotNone(order_configuration_hold(dict(spec, config_semantics_sha256='different'), job))
        test.assertEqual(ready['id'],ledger.claim(ttl=30)['id'])
        test.assertEqual(0,next(r for r in ledger.rows() if r['id']==stale['id'])['attempt'])
        replacement=dict(spec,config_semantics_sha256=configuration_revision(config))
        ledger.revise_order(stale['id'],spec=replacement,expected_spec=identity(spec),decision_id='config-one',reason='explicit')
        with ledger.transaction() as db:
            saved=db.execute("select result from decisions where id='config-one'").fetchone()
            test.assertEqual(spec,json.loads(saved['result'])['previous_spec'])
        test.assertIsNone(order_configuration_hold(replacement,job))
        test.assertEqual({'model':'kept','max_tokens':200},_connection_independent({'api_key':'synthetic','model':'kept','max_tokens':200}))


def verify_test_isolation(test):
    from scripts import run_production_tests as runner
    import os,sys,subprocess,shutil
    with TemporaryDirectory() as tmp:
        source=Path(tmp)/'source';destination=Path(tmp)/'isolated'
        (source/'configs').mkdir(parents=True);(source/'tests').mkdir()
        requirements=source/'requirements.txt'
        requirements.write_text('Pillow>=10,<12\n',encoding='utf-8')
        sentinel='SYNTHETIC-INLINE-CREDENTIAL'
        (source/'configs/api_registry.json').write_text(json.dumps({'api_key':sentinel,'key':sentinel,'token':sentinel,
            'providers':[{'api_key':sentinel,'url':'https://fixture.invalid/?key='+sentinel}]}))
        shutil.copy2(Path(__file__).with_name('offline_guard.py'),source/'tests/offline_guard.py')
        (source/'tests/__init__.py').write_text('')
        with patch.object(runner,'ROOT',source):runner._copy_test_inputs(destination)
        test.assertEqual(requirements.read_bytes(),(destination/'requirements.txt').read_bytes())
        test.assertNotIn(sentinel,(destination/'configs/api_registry.json').read_text())
        code="import sys,os; assert getattr(sys,'_factory_offline_tests',False); open(os.devnull,'w').close(); sys.audit('socket.connect',None,('127.0.0.1',9))\nfor event,args in [('socket.connect',(None,('8.8.8.8',443))),('socket.getaddrinfo',('fixture.invalid',443,None,None,None))]:\n try: sys.audit(event,*args)\n except OSError: pass\n else: raise AssertionError('External network boundary missing')\n"
        env={k:v for k,v in os.environ.items() if k.upper() in {'SYSTEMROOT','WINDIR','PATH','TEMP','TMP'}}
        env['PYTHONPATH']=str(destination)
        result=subprocess.run([sys.executable,'-B','-c',code],cwd=destination,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=10)
        test.assertEqual(0,result.returncode,result.stdout)


def verify_sku_identifiers(test):
    from core.job import _validate_business_input,business_for_sku,JobError
    job={'seller_id':'fixture','brand':'Fixture','marketplace':'US','category_id':'bathroom_cabinet','seed_asin':'B000000001'}
    data={'schema':'business-input-v2','scope':dict(job),'source':'Operator SKU identifiers',
        'maintenance':'operator_managed','values':{'gtin_exempt':False},'sku_values':{
        'SKU-A':{'product_id_type':'UPC','product_id':'036000291452'},
        'SKU-B':{'product_id_type':'UPC','product_id':'012345678905'}}}
    _validate_business_input(data,job)
    job['business_input']=data
    test.assertNotEqual(business_for_sku(job,'SKU-A',submit_ready=True)['product_id'],business_for_sku(job,'SKU-B',submit_ready=True)['product_id'])
    data['sku_defaults']={'product_id_type':'UPC','product_id':'036000291452'}
    with test.assertRaises(JobError):_validate_business_input(data,job)
