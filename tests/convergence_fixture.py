"""Current transport/receipt boundaries retained after retiring the review loop."""
from pathlib import Path
import json
import tempfile
from unittest.mock import patch


def verify_recovery_and_binding(test):
    verify_unsubmitted_image_reservation(test)
    from core.visual_design_kit_compiler import bind_planner_response
    inventory=[dict(role='scene',source_id='source_01')]
    planned=bind_planner_response(dict(image_briefs=[dict(role='scene',image_direction={'product_sources':['source_07']})]),inventory)
    test.assertEqual('source_01',planned['image_briefs'][0]['source_id'])
    test.assertEqual(['source_07'],planned['image_briefs'][0]['image_direction']['product_sources'])
    invalid=bind_planner_response(dict(image_briefs=[dict(role='scene',source_id='source_07')]),inventory)
    test.assertIn('_wire_error',invalid['image_briefs'][0])
    from core.image_response import (begin_response,submit_response,response_directory,response_binding,
        authorize_unknown_resend,resolve_response,recover_response)
    from core.image_provider_common import ProviderTransportError
    with tempfile.TemporaryDirectory() as tmp:
        job=Path(tmp);task=dict(job_dir=tmp,logical_task_id='generate:B1:main',task_fingerprint='a'*64,prompt='fixed')
        audit=dict(logical_task_id=task['logical_task_id'],response_binding=response_binding(task),provider='fixture',request_id='one')
        receipt=begin_response(response_directory(task),provider='fixture',audit=audit);submit_response(receipt,audit)
        test.assertFalse(authorize_unknown_resend(task))
        with test.assertRaises(ProviderTransportError):recover_response(task)
        resolve_response(job,receipt.relative_to(job).as_posix(),action='approve_one_resend',reason='One explicit replacement')
        test.assertTrue(authorize_unknown_resend(task))
        first=begin_response(response_directory(task),provider='fixture',audit=audit)
        second=begin_response(response_directory(task),provider='fixture',audit=audit)
        submit_response(first,audit)
        with test.assertRaises(ProviderTransportError):submit_response(second,audit)
    with tempfile.TemporaryDirectory() as tmp:
        job=Path(tmp);task=dict(job_dir=tmp,logical_task_id='generate:B1:main',task_fingerprint='a'*64,prompt='fixed')
        audit=dict(logical_task_id=task['logical_task_id'],response_binding=response_binding(task),provider='fixture',request_id='one')
        receipt=begin_response(response_directory(task),provider='fixture',audit=audit);submit_response(receipt,audit)
        test.assertFalse(authorize_unknown_resend(task),'A retired global string cannot authorize another request')
        with test.assertRaises(ProviderTransportError):recover_response(task)
        resolve_response(job,receipt.relative_to(job).as_posix(),action='approve_one_resend',reason='Only this original receipt')
        test.assertTrue(authorize_unknown_resend(task))
        row=json.loads(receipt.read_text(encoding='utf-8'))
        test.assertEqual('operator',row['resolution']['authorization_source'])
        row['resolution']['expires_at']='2000-01-01T00:00:00+00:00'
        receipt.write_text(json.dumps(row),encoding='utf-8')
        test.assertFalse(authorize_unknown_resend(task))
        resolve_response(job,receipt.relative_to(job).as_posix(),action='approve_one_resend',reason='Renew this unconsumed receipt only')
        test.assertTrue(authorize_unknown_resend(task))
    from core.production import image_pipeline_boundaries
    from tests.audit_delivery_fixture import provider_candidate_fixture
    from core.candidate_state import candidate_inventory
    with tempfile.TemporaryDirectory() as tmp:
        job=Path(tmp);task,manifest,receipt=provider_candidate_fixture(job)
        before={p.relative_to(job).as_posix():p.read_bytes() for p in job.rglob('*') if p.is_file()}
        inventory=candidate_inventory(job)
        test.assertEqual(1,inventory['asset_roles'][0]['candidate_files'])
        counts=image_pipeline_boundaries([dict(child='B1',role='main',formation_status='blocked')],assets=inventory['asset_roles'])
        test.assertEqual(1,counts['planning_blocked']);test.assertEqual(1,counts['stored_candidate'])
        test.assertEqual(0,counts['generation_pending'])
        test.assertEqual(before,{p.relative_to(job).as_posix():p.read_bytes() for p in job.rglob('*') if p.is_file()})
    counts=image_pipeline_boundaries([dict(child='B1',role='main',formation_status='ready',request_outcome='unknown'),
        dict(child='B1',role='scene',formation_status='ready',request_outcome='not_sent')],
        assets=[dict(child='B1',role='scene',request_records=1,unresolved_requests=0)])
    test.assertEqual(1,counts['remote_unknown']);test.assertEqual(1,counts['generation_pending'])


def verify_unsubmitted_image_reservation(test):
    from core.batch_ledger import BatchLedger, request_operation
    from core.image_response import begin_response, finish_response, resolve_response, save_transport_response, submit_response
    from core.image_provider_common import ProviderTransportError
    from core.io import read_json
    from core.service_response import ServiceOutcomeUnknown
    import sqlite3

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        job = root / 'order'
        ledger = BatchLedger(root / 'ledger.sqlite')
        ledger.create(policy={'max_attempts':3}, source_revision='fixture')
        entry = ledger.enqueue({'seed_asin':'B000000001', 'seller_id':'fixture'}, job)
        ledger.initialized(entry['id'])
        original = ledger.claim(ttl=60)
        home = job / 'reports/image_responses' / ('a' * 64)
        audit = {'logical_task_id':'generate:B000000001:main', 'response_binding':home.name, 'request_id':'fixed'}

        def reserve(worker, receipt, contract='same'):
            operation = request_operation(receipt, receipt.stem, read_json(receipt))
            return ledger.reserve(key=worker['id'], lease=worker['lease'], service='image', request_id=receipt.stem,
                                  receipt=str(receipt), operation={**operation, 'image_contract':contract})

        first = begin_response(home, provider='original', audit=audit)
        reserve(original, first)
        second = begin_response(home, provider='original', audit={**audit, 'provider_queue_seconds':0.25,
                                                                  'provider_attempts':{'original':2}})
        with test.assertRaises(ServiceOutcomeUnknown):
            reserve(original, second)  # Live worker owns the only reserved slot.
        ledger.complete(original, state='retry')
        current = ledger.claim(ttl=60)
        with test.assertRaises(ServiceOutcomeUnknown):
            reserve(current, second, 'different bytes')
        test.assertEqual('prepared', read_json(first)['status'])

        # Crash between the receipt CAS and the SQLite commit must preserve the same slot.
        with ledger.transaction() as db:
            db.execute("CREATE TRIGGER inject BEFORE UPDATE OF receipt ON admissions BEGIN SELECT RAISE(ABORT, 'cut'); END;")
        with test.assertRaises(sqlite3.IntegrityError):
            reserve(current, second)
        with ledger.transaction() as db:
            db.execute('DROP TRIGGER inject')
        test.assertEqual(first.stem, reserve(current, second))
        with test.assertRaises(ProviderTransportError):
            submit_response(first, audit)  # A late old sender cannot reach HTTP.
        finish_response(second, 'known_failure')  # The parent saw a child exit before submit.
        third = begin_response(home, provider='original', audit=audit)
        test.assertEqual(first.stem, reserve(current, third))
        with test.assertRaises(ProviderTransportError):
            submit_response(second, audit)
        submit_response(third, audit)
        save_transport_response(third, 'headers', b'', {**audit, 'http_status':524})
        test.assertFalse(finish_response(third, 'known_failure', prepared_only=True))
        test.assertEqual('submitted', read_json(third)['status'])
        ledger.complete(current, state='retry')
        test.assertIsNotNone(ledger.claim(ttl=60))
        with test.assertRaises(ProviderTransportError):
            begin_response(home, provider='original', audit=audit)
        with ledger.transaction() as db:
            admitted = db.execute('SELECT * FROM admissions').fetchall()
            test.assertEqual(1, len(admitted))
            test.assertEqual((first.stem, str(third)), (admitted[0]['id'], admitted[0]['receipt']))
            test.assertEqual([str(first), str(second)], json.loads(admitted[0]['operation'])['unsubmitted_attempts'])
        test.assertEqual(1, ledger.cost()['admitted_requests'])

    # Older prepared reservations predate the physical input hash and lease token.
    # They can be closed locally, but their wire identity cannot be invented.
    from tests.test_remediation_execution import enrolled
    with enrolled() as (ledger, old, job):
        home = job / 'reports/image_responses' / ('a' * 64)
        first = begin_response(home, provider='original', audit=audit)
        reserve(old, first)
        with ledger.transaction() as db:
            saved = json.loads(db.execute('SELECT operation FROM admissions WHERE id=?',(first.stem,)).fetchone()[0])
            del saved['image_contract'], saved['worker_lease']
            db.execute('UPDATE admissions SET operation=? WHERE id=?',(json.dumps(saved),first.stem))
        ledger.complete(old, state='retry')
        current = ledger.claim(ttl=60)
        second = begin_response(home, provider='original', audit=audit)
        with test.assertRaises(ServiceOutcomeUnknown):
            reserve(current, second)
        decision = resolve_response(job, first.relative_to(job).as_posix(), action='confirmed_not_generated',
                                    reason='Clean prepared receipt under the submission mutex')
        test.assertEqual(('known_failure',0), (decision['status'],decision['requests_sent']))
        test.assertEqual(1, ledger.cost()['admitted_requests'])


def verify_gateway_admission(test):
    from core import model_call_health as health
    from core.image_provider_common import ProviderTransportError, ProviderQueueUnavailable
    with tempfile.TemporaryDirectory() as tmp, patch.object(health,'model_call_health_ledger_path',return_value=Path(tmp)/'health.json'):
        for _ in range(2):
            with test.assertRaises(ProviderTransportError):
                with health.image_gateway_attempt('https://gateway.test/v1/images/edits'):
                    raise ProviderTransportError('alias','TLS EOF',ambiguous=True)
        health.reset_provider_run_circuits()
        with test.assertRaises(ProviderQueueUnavailable):
            with health.image_gateway_attempt('https://gateway.test/v1/images/edits'):pass
        with health.image_gateway_attempt('https://independent.test/v1/images/edits'):pass
        with patch.object(health.time,'time',return_value=health.time.time()+181):
            with health.image_gateway_attempt('https://gateway.test/v1/images/edits'):
                with test.assertRaises(ProviderQueueUnavailable):
                    with health.image_gateway_attempt('https://gateway.test/v1/images/edits'):pass
                import subprocess,sys
                code = '''import sys
from pathlib import Path
from unittest.mock import patch
from core import model_call_health as h
from core.image_provider_common import ProviderQueueUnavailable
with patch.object(h,'model_call_health_ledger_path',return_value=Path(sys.argv[1])), patch.object(h.time,'time',return_value=float(sys.argv[2])):
    try:
        with h.image_gateway_attempt('https://gateway.test/v1/images/edits'):print('unexpected admission')
    except ProviderQueueUnavailable:print('blocked')
'''
                result=subprocess.run([sys.executable,'-X','utf8','-c',code,str(Path(tmp)/'health.json'),str(health.time.time())],
                    cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=10)
                test.assertEqual(0,result.returncode,result.stderr);test.assertEqual('blocked',result.stdout.strip())
        with health.image_gateway_attempt('https://gateway.test/v1/images/edits'):pass
