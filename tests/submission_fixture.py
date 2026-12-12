"""Request preparation vs submission, with real temporary ledger and synthetic wire effects."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import socket


def verify_submission_boundaries(test):
    from core import service_response as service
    from core.batch_ledger import BatchLedger,admit_paid_request
    from core.io import read_json
    from tests.workspace_fixture import enroll_test_workspace
    with TemporaryDirectory() as tmp,ExitStack() as stack:
        root=Path(tmp);ledger=BatchLedger(root/'ledger.sqlite')
        ledger.create(policy={'workers':1},source_revision='fixture')
        enroll_test_workspace(SimpleNamespace(enterContext=stack.enter_context),ledger)
        row=ledger.enqueue({'seed_asin':'B000000001','seller_id':'fixture'},root);ledger.initialized(row['id']);worker=ledger.claim(ttl=60)
        import os,psutil
        ledger.attach_process(worker,os.getpid(),psutil.Process().create_time())
        stack.enter_context(patch.dict('os.environ',{'FACTORY_BATCH_DB':str(ledger.path),'FACTORY_BATCH_JOB':row['id'],'FACTORY_BATCH_LEASE':worker['lease']}))
        calls=[]
        def before_wire():
            with service.prepare_request():
                admit_paid_request('copy')
                raise OSError('Synthetic local preparation failed after reservation, before HTTP')
        with test.assertRaises(service.RequestNotSent):
            service.perform_request(root/'requests',['copy:A'],{'operation':'copy'},before_wire)
        first=next((root/'requests').glob('*.json'));record=read_json(first)
        test.assertEqual('known_failure',record['status']);test.assertTrue(record['known_not_executed'])
        test.assertEqual('not_sent',record['submission_stage'])
        test.assertEqual(1,ledger.cost()['admitted_requests'],'Proven unsent does not refund a reservation')
        def good():
            with service.prepare_request():admit_paid_request('copy')
            service.start_submission();calls.append('POST');return b'complete synthetic response'
        service.perform_request(root/'requests',['copy:A'],{'operation':'copy'},good)
        service.perform_request(root/'requests',['copy:A'],{'operation':'copy'},good)
        test.assertEqual(['POST'],calls);test.assertEqual(2,ledger.cost()['admitted_requests'])
        def later_error():
            with service.prepare_request():admit_paid_request('copy')
            service.start_submission();calls.append('POST')
            with service.prepare_request():raise socket.gaierror('Later DNS failure after the POST boundary')
        for _ in range(2):
            with test.assertRaises(service.ServiceOutcomeUnknown):
                service.perform_request(root/'requests',['copy:B'],{'operation':'copy'},later_error)
        test.assertEqual(2,len(calls));test.assertEqual(3,ledger.cost()['admitted_requests'])
        with patch.object(service,'write_bytes_atomic',side_effect=OSError('Synthetic disk failure after response')):
            with test.assertRaises(service.ServiceOutcomeUnknown):
                service.perform_request(root/'requests',['copy:C'],{'operation':'copy'},good)
        with test.assertRaises(service.ServiceOutcomeUnknown):
            service.perform_request(root/'requests',['copy:C'],{'operation':'copy'},good)
        test.assertEqual(3,len(calls));test.assertEqual(4,ledger.cost()['admitted_requests'])
        last=[read_json(path) for path in (root/'requests').glob('*.json') if read_json(path)['owners']==['copy:C']][0]
        test.assertEqual('result_returned',last['submission_stage'])
        test.assertFalse(last['known_not_executed'])
    verify_connect_failure_trace(test)


def verify_connect_failure_trace(test):
    from tests.offline_guard import mock_transport_loop
    from core import service_response as service
    from core.vision_gemini_client import _post_json_once
    from core.io import read_json
    import os
    import httpcore
    from httpcore._backends.auto import AutoBackend
    class Wire:
        tls=False
        async def write(self, buffer, **kw):writes.extend(buffer)
        async def read(self, *args, **kw):
            if self.tls:raise httpcore.ReadError('interrupted after POST')
            return b'HTTP/1.1 200 Connection established\r\n\r\n'
        async def aclose(self):pass
        async def start_tls(self, *args, **kw):
            if failure=='tls':raise httpcore.ConnectError('handshake failed')
            self.tls=True
            return self
        def get_extra_info(self, name):return None
    async def connect(*args,**kwargs):
        if failure=='tcp':raise httpcore.ConnectError('connector refusal')
        return Wire()
    with mock_transport_loop(), TemporaryDirectory() as tmp, patch.object(AutoBackend,'connect_tcp',connect):
        url='https://test.invalid/'
        for proxy in (False,True):
            env={k:v for k,v in os.environ.items() if not k.lower().endswith('proxy')}
            env.update({'HTTPS_PROXY':'http://proxy.invalid:8080'} if proxy else {'NO_PROXY':'*'})
            for failure in ('tcp','tls','after_post'):
                sent=failure=='after_post'
                audit={};events=[];writes=bytearray()
                with test.subTest(proxy=proxy,failed=failure),patch.dict(os.environ,env,clear=True),service.request_admission_scope(tmp):
                    with test.assertRaises(OSError if sent else service.RequestNotSent):
                        _post_json_once(url,b'only-post-body',{},timeout_seconds=2,audit=audit,
                                        checkpoint=lambda stage,*_:events.append(stage))
                    test.assertEqual(proxy and failure!='tcp',b'CONNECT ' in writes)
                    test.assertEqual(sent,b'only-post-body' in writes)
                    test.assertEqual(int(sent),events.count('uploaded'))
                    test.assertEqual('unknown' if sent else 'not_sent',audit['request_outcome'])
        failure='tcp'
        root=Path(tmp);audit={};attempts=[]
        def connect_failure():
            service.current_request_admission()['admitted']=True
            attempts.append('connect')
            return _post_json_once(url,{}, {},timeout_seconds=2,audit=audit).encode()
        with test.assertRaises(service.RequestNotSent):
            service.perform_request(root,['observation:A'],{'operation':'observation'},connect_failure)
        record=next(read_json(p) for p in root.glob('*.json') if read_json(p)['owners']==['observation:A'])
        test.assertTrue(record['known_not_executed']);test.assertTrue(record['request_registered'])
        test.assertEqual('connect_failed_before_headers',audit['submission_proof'])
        def after_prior_post():
            service.start_submission()  # Earlier POST boundary in this same owner, not a new request.
            return connect_failure()
        with test.assertRaises(service.ServiceOutcomeUnknown):
            service.perform_request(root,['observation:B'],{'operation':'observation'},after_prior_post)
        with test.assertRaises(service.ServiceOutcomeUnknown):
            service.perform_request(root,['observation:B'],{'operation':'changed'},connect_failure)
        test.assertEqual(2,len(attempts))
