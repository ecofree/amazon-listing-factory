"""Configuration and durable service/image recovery contracts."""
import json,os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def verify_registry_contract(test):
    from core import api_registry,model_router
    with patch.dict(os.environ,{'AMAZON_FACTORY_API_REGISTRY':'{bad'}):
        errors,_=api_registry.validate_registry();test.assertTrue(errors)
        with test.assertRaises(ValueError):api_registry.load_registry_entries()
    image={'name':'fixture','family':'image_generation','scope':['image_generation'],'model':'gpt-image-2',
        'api_type':'openai_images_edit','url':'https://example.invalid/images/edits','key_env':'QC_YC_FIXED_API_KEY',
        'allowed_roles':['main','scene','func','size'],'capabilities':['image_edit','reference_image','square_output'],
        'prompt_max_chars':20000,'protocol_profile':{'request_size':'1024x1024','output_contract':'square'}}
    with patch.dict(os.environ,{'QC_YC_FIXED_API_KEY':'dummy','AMAZON_FACTORY_API_REGISTRY':json.dumps([image])}):
        test.assertTrue(model_router.validate_routes()[0])
        test.assertEqual([],model_router.validate_routes(required_scopes=('image_generation',))[0])
        test.assertEqual([],model_router.validate_routes(required_scopes=())[0])
    clients=[image,*[{'name':scope,'family':'gemini','scope':[scope],'protocol':'openai','base_url':'https://example.invalid/v1',
        'api_key':'dummy','model':'fixture-vision','capabilities':list(api_registry.REQUIRED_SCOPE_CAPABILITIES[scope])}
        for scope in ('visual_planning',)]]
    with patch.dict(os.environ,{'QC_YC_FIXED_API_KEY':'dummy','AMAZON_FACTORY_API_REGISTRY':json.dumps(clients)}):
        test.assertEqual([],model_router.validate_routes()[0])
        test.assertTrue(model_router.clients_for_scope('visual_planning'))
    for retired in ('async_image_generation','openai_chat_completions_image','highwayapi'):
        with patch.dict(os.environ,{'QC_YC_FIXED_API_KEY':'dummy','AMAZON_FACTORY_API_REGISTRY':json.dumps([{**image,'api_type':retired}])}):
            test.assertTrue(api_registry.validate_registry()[0])
            test.assertEqual([],api_registry.image_provider_names())
    from types import SimpleNamespace
    from core.production import JobRunRequest, _assert_production_entry_requirements
    with TemporaryDirectory() as tmp, patch('core.job.load_job', return_value={}), patch(
            'core.template_runtime.load_template_env', return_value={}), patch(
            'core.template_runtime.template_job_with_defaults', return_value={}), patch(
            'core.model_router.validate_routes', return_value=([], [])) as routes:
        request=JobRunRequest(job_dir=Path(tmp),plugin=SimpleNamespace(category_id='fixture'),production=True,dry_run=True)
        _assert_production_entry_requirements(request,['generate'])
        routes.assert_not_called()
        _assert_production_entry_requirements(request,['classify'])
        routes.assert_not_called()


def verify_service_receipts(test):
    from core.service_response import perform_request,resolve_service_response,ServiceOutcomeUnknown
    from core.io import read_json
    from concurrent.futures import ThreadPoolExecutor
    import threading
    with TemporaryDirectory() as tmp:
        root=Path(tmp);identity={'operation':'create','payload':'one'};owners=['child:A']
        calls=[]
        def lost():calls.append('POST');raise TimeoutError('Accepted remotely; reply lost')
        with test.assertRaises(ServiceOutcomeUnknown):perform_request(root,owners,identity,lost)
        with test.assertRaises(ServiceOutcomeUnknown):perform_request(root,owners,identity,lost)
        with test.assertRaises(ServiceOutcomeUnknown):perform_request(root,owners,{**identity,'payload':'changed'},lost)
        test.assertEqual(['POST'],calls)
        test.assertEqual(b'sibling',perform_request(root,['child:B'],identity,lambda:b'sibling'))
        receipt=next(p for p in root.glob('*.json') if read_json(p)['owners']==owners)
        resolve_service_response(receipt,action='approve_one_retry',reason='Operator accepts duplicate-operation risk')
        test.assertEqual(b'recovered',perform_request(root,owners,identity,lambda:(calls.append('POST') or b'recovered')))
        test.assertEqual(b'recovered',perform_request(root,owners,identity,lost));test.assertEqual(2,len(calls))
        test.assertEqual('retry_authorized',read_json(receipt)['status'],'Original resolution remains immutable history')
        unrelated=next(p for p in root.glob('*.json') if read_json(p)['owners']==['child:B'])
        unrelated.with_suffix('.response').write_bytes(b'changed sibling bytes')
        test.assertEqual(b'recovered',perform_request(root,owners,identity,lost),'Unrelated corrupt bytes must not revoke this intact owner')
        with test.assertRaises(ServiceOutcomeUnknown):perform_request(root,['child:B'],identity,lost)
        # Atomic reservation is shared across racing callers; no second side effect.
        started=threading.Event();release=threading.Event();count=[]
        def slow():count.append('POST');started.set();release.wait(2);return b'once'
        with ThreadPoolExecutor(2) as pool:
            first=pool.submit(perform_request,root,['child:C'],identity,slow);test.assertTrue(started.wait(1))
            with test.assertRaises(ServiceOutcomeUnknown):perform_request(root,['child:C'],identity,slow)
            release.set();test.assertEqual(b'once',first.result(2))
        test.assertEqual(['POST'],count)
        # A local disk error AFTER a response cannot refund submission or permit resend.
        after=[]
        def received():after.append('POST');return b'complete paid result'
        with patch('core.service_response.write_bytes_atomic',side_effect=PermissionError('disk write denied')):
            with test.assertRaises(ServiceOutcomeUnknown):
                perform_request(root,['child:D'],identity,received)
        with test.assertRaises(ServiceOutcomeUnknown):perform_request(root,['child:D'],identity,received)
        test.assertEqual(['POST'],after)
        from core.service_response import current_request_admission
        import socket
        submitted=[]
        def post_then_dns():
            current_request_admission()['admitted']=True
            submitted.append('POST')
            raise socket.gaierror('A later DNS failure cannot undo the original POST')
        for _ in range(2):
            with test.assertRaises(ServiceOutcomeUnknown):perform_request(root,['child:E'],identity,post_then_dns)
        test.assertEqual(['POST'],submitted)
        from core.io import write_json
        receipt_e=next(p for p in root.glob('*.json') if read_json(p)['owners']==['child:E'])
        resolve_service_response(receipt_e,action='approve_one_retry',reason='Explicit one-receipt authorization')
        row=read_json(receipt_e);row['resolution']['expires_at']='2000-01-01T00:00:00+00:00';write_json(receipt_e,row)
        with test.assertRaises(ServiceOutcomeUnknown):perform_request(root,['child:E'],identity,post_then_dns)
        resolve_service_response(receipt_e,action='approve_one_retry',reason='Explicit renewal after expiry')
        test.assertEqual(b'recovered',perform_request(root,['child:E'],identity,lambda:b'recovered'))


def verify_apify_auth_recovery(test):
    from tests.test_remediation_execution import enrolled
    from core.source_fetch.apify_client import ApifyClient
    from core.service_response import RequestRejected
    from core.status import exception_recovery
    from core import production_batch as batch
    from core.io import read_json,write_json
    import io,urllib.error
    with enrolled() as (ledger,row,job),patch.dict(os.environ,APIFY_TOKEN='old'):
        client=ApifyClient('old','fixture',receipt_root=job/'source/apify_requests');calls=[]
        def refused(request,**kwargs):
            calls.append(request.get_method())
            raise urllib.error.HTTPError(request.full_url,401,'Unauthorized',{},io.BytesIO(b'{"error":{"type":"user-or-token-not-found"}}'))
        with patch('core.source_fetch.apify_client.urllib.request.urlopen',side_effect=refused):
            for _ in range(2):
                with test.assertRaises(RequestRejected) as caught:client.fetch_product('B000000001')
        test.assertEqual(['POST'],calls)
        receipt=next((job/'source/apify_requests').glob('*.json'));saved=read_json(receipt)
        test.assertEqual('known_failure',saved['status']);test.assertEqual(401,saved['http_status'])
        test.assertTrue(saved['known_not_executed']);test.assertTrue(receipt.with_suffix('.rejection').is_file())
        status,metadata=exception_recovery(caught.exception,'fetch')
        test.assertEqual(('retryable','configuration_failure'),(status,metadata['reason_code']))
        write_json(job/'job_state.json',{'tasks':{'fetch':{'owner_stage':'fetch','status':status,**metadata}}})
        batch._settle(ledger,row,expired=False)
        current=ledger.rows()[0];test.assertEqual('exception',current['state'])
        test.assertFalse(ledger.requeue(row['id'],review_revision=batch.review_revision(job,ledger=ledger)))
        os.environ['APIFY_TOKEN']='restored'
        test.assertTrue(ledger.requeue(row['id'],review_revision=batch.review_revision(job,ledger=ledger)))
        current=ledger.claim(ttl=120);os.environ['FACTORY_BATCH_LEASE']=current['lease']
        def accepted(request,**kwargs):
            method=request.get_method();calls.append(method)
            data={'data':{'id':'original-run'}} if method=='POST' else (
                {'data':{'status':'SUCCEEDED','defaultDatasetId':'original-data'}} if '/actor-runs/' in request.full_url else [{'asin':'B000000001'}])
            return io.BytesIO(json.dumps(data).encode())
        with patch('core.source_fetch.apify_client.urllib.request.urlopen',side_effect=accepted):
            for token in ('restored','later-rotation'):
                ApifyClient(token,'fixture',receipt_root=receipt.parent).fetch_product('B000000001')
        test.assertEqual(2,calls.count('POST'),'Changed credential recovers once; later rotation reuses the successful original run')
        test.assertEqual(2,ledger.cost()['admitted_requests'])

    # A rejected account must not strand healthy pool members; a saved run is
    # still read with its original account after the pool order changes.
    with enrolled() as (ledger,row,job):
        client=ApifyClient(['invalid','account-a','account-b'],'fixture',receipt_root=job/'source/apify_requests')
        calls=[]
        def pooled(request,**kwargs):
            credential=request.get_header('Authorization');method=request.get_method()
            calls.append((method,credential))
            if credential=='Bearer invalid':
                raise urllib.error.HTTPError(request.full_url,401,'Unauthorized',{},io.BytesIO(b'{"error":{"type":"user-or-token-not-found"}}'))
            if method!='POST':test.assertEqual('Bearer account-a',credential)
            data={'data':{'id':'original-run'}} if method=='POST' else (
                {'data':{'status':'SUCCEEDED','defaultDatasetId':'original-data'}} if '/actor-runs/' in request.full_url else [{'asin':'B000000001'}])
            return io.BytesIO(json.dumps(data).encode())
        with patch('core.source_fetch.apify_client.urllib.request.urlopen',side_effect=pooled):
            test.assertEqual('B000000001',client.fetch_product('B000000001')['asin'])
            restored=ApifyClient(['account-b','account-a','invalid'],'fixture',receipt_root=client.receipt_root)
            test.assertEqual('B000000001',restored.fetch_product('B000000001')['asin'])
        test.assertEqual(2,sum(method=='POST' for method,_ in calls))
        test.assertEqual(2,ledger.cost()['admitted_requests'])

    # Only the original transport's bounded refusal permits another route.
    for actor, status, error_type, truncated, expected_paths in [
        ('actor-tasks/fixture', 0, '', False, ['actor-tasks']),
        ('fixture', 404, 'record-not-found', False, ['acts','actor-tasks']),
        ('fixture', 429, 'rate-limit-exceeded', False, ['acts','acts']),
        ('fixture', 404, 'upstream-error', False, ['acts']),
        ('fixture', 429, 'rate-limit-exceeded', True, ['acts']),
    ]:
        with enrolled() as (ledger,row,job):
            client=ApifyClient(['first','second'],actor,receipt_root=job/'source/apify_requests')
            paths=[]
            def remote(request,**kwargs):
                if request.get_method() == 'POST':
                    paths.append(request.full_url.split('/')[4])
                    if status and len(paths) == 1:
                        body=json.dumps({'error':{'type':error_type}}).encode()
                        length=str(len(body) + int(truncated))
                        raise urllib.error.HTTPError(request.full_url,status,'fixture',{'Content-Length':length},io.BytesIO(body))
                    data={'data':{'id':'existing-run'}}
                else:
                    data=({'data':{'status':'SUCCEEDED','defaultDatasetId':'items'}} if '/actor-runs/' in request.full_url
                          else [{'asin':'B000000001'}])
                return io.BytesIO(json.dumps(data).encode())
            with patch('core.source_fetch.apify_client.urllib.request.urlopen',side_effect=remote):
                if status and len(expected_paths)==1:
                    from core.service_response import ServiceOutcomeUnknown
                    for _ in range(2):
                        with test.assertRaises(ServiceOutcomeUnknown):
                            client.fetch_product('B000000001')
                else:
                    for _ in range(2):
                        test.assertEqual('B000000001',client.fetch_product('B000000001')['asin'])
            test.assertEqual(expected_paths, paths)
            test.assertEqual(len(paths),ledger.cost()['admitted_requests'])


def verify_upstream_unknown_post(test):
    from core.source_fetch.apify_client import ApifyClient
    from core.copy_writer import CopyWriterConfig,_post_chat_completion,CopyWriterError
    from core.service_response import ServiceOutcomeUnknown
    import urllib.error
    with TemporaryDirectory() as tmp:
        root=Path(tmp);payload={'asins':['B000000001']}
        client=ApifyClient('dummy','offline~actor',receipt_root=root/'fetch')
        with patch.object(client,'_json_request',side_effect=urllib.error.URLError('Reply lost after acceptance')) as send:
            for _ in range(2):
                with test.assertRaises(ServiceOutcomeUnknown):client._post_run('https://api.apify.com/v2/acts/offline/runs',payload,token='dummy')
            test.assertEqual(1,send.call_count)
        recovered=ApifyClient('dummy','offline~actor',receipt_root=root/'fetch-known',poll_seconds=0)
        methods=[]
        def existing_run(url,**kwargs):
            method=kwargs.get('method','GET');methods.append(method)
            if method=='POST':return {'data':{'id':'same-run'}}
            if '/actor-runs/' in url:return {'data':{'status':'SUCCEEDED','defaultDatasetId':'same-dataset'}}
            return [{'asin':'B000000001'}]
        with patch.object(recovered,'_json_request',side_effect=existing_run):
            recovered.fetch_product('B000000001');recovered.fetch_product('B000000001')
        test.assertEqual(1,methods.count('POST'));test.assertEqual(4,methods.count('GET'))
        config=CopyWriterConfig(True,'dummy','https://example.invalid','fixture',10,receipt_root=root/'copy',request_owners=('B1',))
        with patch('core.copy_writer.urllib.request.urlopen',side_effect=urllib.error.URLError('Reply lost after acceptance')) as send:
            for _ in range(2):
                with test.assertRaises(CopyWriterError):_post_chat_completion(config,{'messages':[]})
            test.assertEqual(1,send.call_count)
def verify_unavailable_image_result(test):
    from core.image_response import (begin_response,submit_response,save_transport_response,save_response,response_directory,response_binding,
        recover_response,materialize_response,resolve_response,authorize_unknown_resend)
    from core.image_provider_common import CandidateCommitError, ImageOutputRejected
    from core import image_provider_transport as transport
    from core.io import read_json
    from types import SimpleNamespace
    from tests.image_boundary_fixture import native_bytes
    with TemporaryDirectory() as tmp:
        job=Path(tmp);task={'job_dir':tmp,'logical_task_id':'generate:B1:main','task_fingerprint':'a'*64,'candidate_revision':0,'prompt':'test','generation_references':[]}
        audit={'logical_task_id':task['logical_task_id'],'response_binding':response_binding(task),'request_id':'lost-url','provider':'fixture'}
        receipt=begin_response(response_directory(task),provider='fixture',audit=audit);submit_response(receipt,audit)
        body=b'{"data":[{"url":"https://example.invalid/expired.png"}]}'
        save_transport_response(receipt,'body',body,audit)
        with test.assertRaises(ValueError):resolve_response(job,str(receipt),action='approve_unavailable_result_resend',reason='No failure evidence yet')
        response=SimpleNamespace(status_code=404,headers={},close=lambda:None)
        with patch.object(transport,'request_public_url',return_value=response),patch.object(transport,'image_url_download_attempts',return_value=1):
            with test.assertRaises(CandidateCommitError):materialize_response(receipt)
        test.assertEqual(404,read_json(receipt)['download_failure']['http_status'])
        result=resolve_response(job,str(receipt),action='approve_unavailable_result_resend',reason='Operator confirms the original result is unrecoverable; duplicate charge risk accepted')
        test.assertEqual('resend_authorized',result['status']);test.assertTrue(authorize_unknown_resend(task))
        test.assertEqual({},recover_response(task));test.assertEqual(body,receipt.with_suffix('.http').read_bytes())
        replacement=begin_response(response_directory(task),provider='fixture',audit=audit);submit_response(replacement,audit)
        test.assertEqual([receipt.name],read_json(replacement)['replaces'])
        with test.assertRaises(Exception):begin_response(response_directory(task),provider='fixture',audit=audit)
        # Late valid bytes outrank unused authorization and must never be discarded.
        separate={**task,'logical_task_id':'generate:B2:main'};new_audit={**audit,'logical_task_id':separate['logical_task_id'],'response_binding':response_binding(separate)}
        saved=begin_response(response_directory(separate),provider='fixture',audit=new_audit);submit_response(saved,new_audit)
        save_response(saved,native_bytes(),new_audit)
        with test.assertRaises(ValueError):resolve_response(job,str(saved),action='approve_unavailable_result_resend',reason='A valid native result is not unavailable')
        test.assertFalse(authorize_unknown_resend(separate))
        bad={**task,'logical_task_id':'generate:B3:func'}
        invalid_audit={**audit,'logical_task_id':bad['logical_task_id'],'response_binding':response_binding(bad)}
        damaged=begin_response(response_directory(bad),provider='fixture',audit=invalid_audit)
        submit_response(damaged,invalid_audit)
        save_transport_response(damaged,'body',b'{"data":[{"b64_json":"incomplete',invalid_audit)
        from core.image_generation import _failure, _generation_failure_status
        from core.status import automatic_retry_allowed
        with test.assertRaises(ImageOutputRejected) as exc:
            materialize_response(damaged)
        failure=_failure(bad,owner='generation_finalize',error=str(exc.exception),
                         status=_generation_failure_status(exc.exception),cause=exc.exception)
        test.assertEqual('image_response_invalid',failure['task']['reason_code'])
        test.assertFalse(automatic_retry_allowed({**failure['task'],'status':failure['task_status']}))
        test.assertEqual('output_rejected',read_json(damaged)['status'])
        with patch.object(transport,'_decode_image_response',side_effect=AssertionError('Same invalid body decoded again')):
            with test.assertRaises(ImageOutputRejected):recover_response(bad)
        test.assertFalse(authorize_unknown_resend(bad))
