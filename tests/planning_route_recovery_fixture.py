"""Planning failover through real journal and SQLite admissions; transport stays offline."""
from tests.reliability_fixture import registered_calls
from contextlib import ExitStack,contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import urllib.error
from unittest.mock import patch


def verify_route_recovery(test):
    import psutil
    from core.batch_ledger import BatchLedger
    from core.io import write_json
    from core.planning_journal import PlanningJournal, PlanningJournalError, PlanningRecoveryExhausted, PlanningResponsePending
    from core.service_response import start_submission
    from core.visual_semantics import _attempt_trace
    from core import vision_gemini_client as vision

    primary=dict(name='primary',model='gemini-a',protocol='openai',base_url='https://primary.invalid/v1',
                 api_key='fixture-primary',key_env='PRIMARY_FIXTURE_KEY')
    secondary={**primary,'name':'secondary','model':'gemini-b','base_url':'https://secondary.invalid/v1',
               'api_key':'fixture-secondary','key_env':'SECONDARY_FIXTURE_KEY'}
    for failure in ('malformed','timeout','rejected','both_rejected','unsent_primary','stored_tool_queue','cooled_primary','primary_returns','peer_failed_in_queue','railway','lookup_miss','terminal_railway',
                    'official_timeout','official_delayed','original_returned','gateway_original','regional_524',
                    'order_500','order_524','order_off','order_twice','order_partial','order_interrupted','order_idle'):
        with test.subTest(planning_recovery=failure),TemporaryDirectory() as tmp,ExitStack() as stack:
            job=Path(tmp)/'job';job.mkdir()
            if failure.startswith('order_'):
                (job/'job.json').write_text(json.dumps({'retry_initial_planning':failure!='order_off'}))
            ledger=BatchLedger(Path(tmp)/'batch.sqlite')
            ledger.create(policy={'workers':1},source_revision='fixture')
            row=ledger.enqueue({'purpose':'provider_diagnostic'},job);ledger.initialized(row['id'])
            worker=ledger.claim(ttl=60,key=row['id']);ledger.attach_process(worker,os.getpid(),psutil.Process().create_time())
            stack.enter_context(patch.dict(os.environ,FACTORY_BATCH_DB=str(ledger.path),FACTORY_BATCH_JOB=row['id'],FACTORY_BATCH_LEASE=worker['lease']))
            stack.enter_context(patch('core.production_batch.production_revision',return_value='fixture'))
            stack.enter_context(patch('core.batch_ledger.workspace_ledger_path',return_value=ledger.path))
            railway=failure in {'railway','lookup_miss','terminal_railway','official_timeout','official_delayed','original_returned','gateway_original'}
            first={**primary,'base_url':'https://fixture.up.railway.app/v1'} if railway else primary
            if failure=='regional_524':
                stack.enter_context(patch('core.model_call_health.model_call_health_ledger_path',return_value=job/'nodes.json'))
                stack.enter_context(patch('core.provider_policy.planning_nodes',
                    return_value={'https://regional.up.railway.app/v1':'regional',first['base_url']:'main'}))
            official={**secondary,'model':first['model'],'name':'official','base_url':'https://api.openai.com/v1'}
            recoverable=failure in {'original_returned','gateway_original'}
            if recoverable or failure in {'lookup_miss','stored_tool_queue'}:
                from core.planning_lookup import lookup_binding
                first.update(capabilities=['stored_chat_completions'])
                stack.enter_context(patch('core.provider_smoke_store.read_smoke_results',return_value=[{'scope':'visual_planning',
                    'provider':first['name'],'steps':[{'stored_completion_verified':lookup_binding(first)}]}]))
            routes=stack.enter_context(patch.object(vision,'gemini_clients',return_value=[first,secondary,official]
                                       if railway and failure!='official_delayed' else [first,secondary]))
            stack.enter_context(patch.object(vision,'ordered_gemini_clients',side_effect=lambda clients,*a,**k:clients))
            stack.enter_context(patch.object(vision,'model_provider_cooldown_active',return_value=False))
            stack.enter_context(patch('core.model_call_health.model_provider_cooldown_active',
                side_effect=lambda **k:failure=='cooled_primary' and k['provider']=='primary'))
            from core.image_provider_common import ProviderQueueUnavailable
            checked=[]
            if failure=='peer_failed_in_queue':
                stack.enter_context(patch.object(vision,'model_health_scores',
                    side_effect=lambda **k:{'secondary':-1} if len(checked)>=2 else {}))
            @contextmanager
            def slot(provider,**kwargs):
                checked.append(provider)
                if failure=='peer_failed_in_queue' and len(checked)==1:raise ProviderQueueUnavailable(provider,'Busy')
                if failure=='primary_returns' and len(checked)<3:raise ProviderQueueUnavailable(provider,'Busy')
                if provider=='vision_primary' and failure in {'unsent_primary','stored_tool_queue','original_returned'}:
                    import time
                    left=kwargs['deadline']-time.monotonic() if kwargs['deadline'] is not None else float('inf')
                    test.assertGreater(left,0)
                    test.assertLess(left,2)
                    if failure!='original_returned':raise ProviderQueueUnavailable(provider,'Busy before admission')
                yield
            stack.enter_context(patch.object(vision,'provider_concurrency_slot',side_effect=slot))
            stack.enter_context(patch.object(vision,'_record_vision_model_event'))
            stack.enter_context(patch.object(vision,'provider_run_circuit_open',return_value=False))
            stack.enter_context(patch.object(vision,'admit_provider_probe',return_value=True))
            journal=PlanningJournal(job/'journal.json',child='B1',scope_key='scope')
            sent=[]
            def post(url,body,*,headers,audit,**kwargs):
                kwargs['checkpoint']('submission_started',{'response_complete':False})
                start_submission();kwargs['on_submit']();sent.append((url,json.loads(body)['model']))
                if failure.startswith('order_') and (len(sent)==1 or failure=='order_twice'):
                    if failure in {'order_partial','order_interrupted'}:
                        kwargs['checkpoint']('transport_interrupted',dict(request_body_sent_ms=8,http_status=200,
                            response_complete=False,response_bytes=int(failure=='order_partial')))
                        raise TimeoutError('Stream interrupted')
                    status=500 if failure=='order_500' else 524
                    raw=b'gateway error'
                    kwargs['checkpoint']('body_received',dict(http_status=status,request_body_sent_ms=8,
                        response_complete=True,response_bytes=len(raw)),raw)
                    audit.update(http_status=status,response_complete=True,_response_body=raw.decode())
                    raise urllib.error.HTTPError(url,status,'gateway',{},io.BytesIO(raw))
                if failure=='malformed':
                    kwargs['checkpoint']('body_received',{'http_status':200,'response_complete':True,'response_bytes':1},b'{')
                    audit.update(http_status=200,response_complete=True,_response_body='{')
                    return '{'
                if failure=='regional_524' or failure=='gateway_original' and url.startswith(first['base_url']):
                    raw=b'gateway timed out'
                    kwargs['checkpoint']('body_received',{'http_status':524,'response_complete':True,'response_bytes':len(raw)},raw)
                    audit.update(http_status=524,response_complete=True,_response_body=raw.decode())
                    raise urllib.error.HTTPError(url,524,'timeout',{},io.BytesIO(raw))
                if failure=='both_rejected' or len(sent)==1 and failure in {'rejected','terminal_railway'}:
                    raw=b'{"error":{"type":"authentication_error"}}'
                    audit.update(http_status=401,response_complete=True,_response_body=raw.decode('utf-8'))
                    raise urllib.error.HTTPError(url,401,'Unauthorized',{},io.BytesIO(raw))
                if (url.startswith(first['base_url']) and failure not in {'primary_returns','peer_failed_in_queue'}) or failure=='official_timeout':
                    audit.update(http_status=200,response_complete=False)
                    raise TimeoutError('Submitted request lost its reply')
                audit.update(http_status=200,response_complete=True)
                return json.dumps({'choices':[{'message':{'content':'planned'}}]})
            stack.enter_context(patch.object(vision,'_post_json_once',side_effect=post))
            def invoke(identity,trace,provider):
                (trace/'request.txt').write_text('offline planning',encoding='utf-8')
                def observe(event):
                    if event.get('event')=='request_count':journal.physical(identity,event['physical_request_count'])
                _,record=_attempt_trace(trace/'attempts.json',observer=observe)
                return vision.gemini_stream_generate('offline planning',[],client_scope='visual_planning',
                    preferred_client_name=provider,attempt_observer=record)
            def execute():
                return journal.execute_request('plan',job=job,trace=job/'trace',
                    context={'initial_key':'bound-fixture-plan'},invoke=invoke)
            if failure.startswith('order_'):
                if failure in {'order_twice','order_off','order_partial'}:
                    for _ in range(2):
                        with test.assertRaises(PlanningResponsePending):execute()
                    test.assertEqual(2 if failure=='order_twice' else 1,len(sent))
                else:
                    if failure=='order_idle':
                        with patch.object(journal,'_order_retry',side_effect=InterruptedError):
                            with test.assertRaises(InterruptedError):execute()
                        queued=[]
                        journal.recover_idle_requests(job,now=1,queue=queued.append)
                        test.assertEqual(1,len(queued))
                        test.assertTrue(queued[0]['authorization_id'])
                        with test.assertRaises(PlanningResponsePending):
                            journal.execute_request('plan',job=job,trace=job/'other',context={'initial_key':'changed'},invoke=invoke)
                        test.assertEqual(1,len(sent))
                    key,_,reply=journal.execute_request('plan',job=job,trace=job/'restart',
                        context={'initial_key':'bound-fixture-plan'},invoke=invoke) if failure=='order_idle' else execute()
                    test.assertEqual('planned',reply)
                    test.assertEqual(['gemini-a','gemini-b'],[model for _,model in sent])
                    history=journal.read()['requests']
                    original,=history[key]['replaces']
                    test.assertEqual(key,history[original]['resolution']['consumed_by'])
                test.assertEqual(len(sent),ledger.cost()['admitted_requests'])
                ledger.complete(worker,state='diagnosed')
                continue
            if failure=='regional_524':
                for _ in range(2):
                    with test.assertRaises(PlanningResponsePending):execute()
                test.assertEqual([('https://regional.up.railway.app/v1/chat/completions','gemini-a')],sent)
                key,=journal.read()['requests']
                original=journal.read()['requests'][key]
                test.assertEqual(('unknown','primary','regional.up.railway.app',1),
                    (original['status'],original['submission']['provider'],original['submission']['endpoint_host'],ledger.cost()['admitted_requests']))
                test.assertNotIn('official_model',journal.resolve_request(key,reason='Preview only',preview=True)['resolution'])
                ledger.complete(worker,state='diagnosed')
                continue
            if failure=='malformed':
                from core.vision_errors import VisionRequestError
                def enter(key,folder):
                    return journal.execute_request('plan',job=job,trace=job/folder,context={'initial_key':key},invoke=invoke)
                with test.assertRaises(VisionRequestError):enter('same','first')
                with test.assertRaisesRegex(PlanningJournalError,'body received but unreadable'):enter('same','again')
                test.assertEqual(len(sent),1)
                with test.assertRaises(VisionRequestError):enter('changed','different')
                test.assertEqual(len(sent),2)
                ledger.complete(worker,state='diagnosed')
                continue
            if railway:
                def original(client,url,key):
                    test.assertEqual(1,len(sent));test.assertEqual(first['base_url']+'/chat/completions',url)
                    test.assertEqual(vision.request_key_for_planning(next(iter(journal.read()['requests']))),key)
                    return None if failure=='lookup_miss' else ('original-id',b'{"choices":[{"message":{"content":"recovered original"}}]}')
                with patch('core.planning_lookup.read_stored_completion',side_effect=original) as get:
                    if not recoverable and failure!='terminal_railway':
                        for _ in range(2):
                            with test.assertRaises(PlanningResponsePending):execute()
                        journal=PlanningJournal(journal.path,child='B1',scope_key='scope',initialize=False)
                        arrivals=[];journal.recover_idle_requests(job,queue=arrivals.append,now=0)
                        test.assertEqual((1,[]),(len(sent),arrivals))
                        original_key,=journal.read()['requests']
                        if failure in {'railway','lookup_miss'}:
                            test.assertEqual(int(failure=='lookup_miss'),get.call_count)
                            status=journal.recovery_status(job,original_key,journal.read()['requests'][original_key])
                            test.assertEqual('no_match' if failure=='lookup_miss' else 'lookup_unsupported',status['last_lookup']['result'])
                            test.assertNotIn('resolution',journal.read()['requests'][original_key])
                            ledger.complete(worker,state='diagnosed')
                            continue
                        journal.resolve_request(original_key,reason='Explicit authorization for this original request')
                        if failure=='official_delayed':
                            with test.assertRaises(PlanningResponsePending):execute()
                            journal.recover_idle_requests(job,queue=arrivals.append,now=1)
                            event,=arrivals;journal.dispatched_arrival(event['request_id'],event['evidence'])
                            journal.recover_idle_requests(job,queue=arrivals.append,now=2)
                            test.assertEqual((1,1),(len(sent),len(arrivals)));routes.return_value=[first,secondary,official]
                    if failure=='official_timeout':
                        for _ in range(2):
                            with test.assertRaises(PlanningResponsePending):execute()
                    else:
                        result_key,dispatch,reply=execute()
                        test.assertEqual('recovered original' if recoverable else 'planned',reply)
                        if not recoverable:
                            (dispatch/'provider_response.txt').write_text(reply,encoding='utf-8')
                            journal.settle(result_key,result_path=(dispatch/'provider_response.txt').relative_to(job).as_posix())
                            journal=PlanningJournal(journal.path,child='B1',scope_key='scope',initialize=False)
                            test.assertEqual(reply,execute()[2])
                    test.assertEqual(int(recoverable),get.call_count)
                requests=journal.read()['requests'];first_key,old=next(iter(requests.items()))
                test.assertEqual(1,old['physical_count'])
                if recoverable:
                    test.assertEqual(1,len(sent));test.assertEqual('received',old['status'])
                    if failure=='gateway_original':
                        test.assertTrue((job/'trace/http_response.receipt').read_bytes().endswith(b'gateway timed out'))
                        test.assertEqual('trace/stored_response.receipt',old['result_path'])
                else:
                    test.assertEqual([first['base_url']+'/chat/completions',official['base_url']+'/chat/completions'],[url for url,_ in sent])
                    test.assertEqual('rejected' if failure=='terminal_railway' else 'unknown',old['resolution']['original_outcome'])
                    test.assertEqual([first_key],requests[old['resolution']['consumed_by']]['replaces'])
                ledger.complete(worker,state='diagnosed')
                continue
            if failure=='timeout':
                for _ in range(2):
                    with test.assertRaises(PlanningResponsePending):execute()
                test.assertEqual('unknown',next(iter(journal.read()['requests'].values()))['status'])
            elif failure=='both_rejected':
                with test.assertRaises(PlanningRecoveryExhausted):execute()
                from core.status import exception_recovery
                state,recovery=exception_recovery(PlanningRecoveryExhausted('bounded stop'),'brief')
                test.assertEqual('blocked',state);test.assertFalse(recovery['remote_request_allowed'])
                with test.assertRaises(PlanningRecoveryExhausted):execute()
                test.assertEqual('closed',list(journal.read()['requests'].values())[-1]['status'])
            else:
                identity,trace,result=execute();test.assertEqual('planned',result)
                write_json(trace/'result.json',{'result':result});journal.settle(identity,result_path=(trace/'result.json').relative_to(job).as_posix())
            expected=[] if failure in {'timeout','primary_returns','peer_failed_in_queue'} else [('https://secondary.invalid/v1/chat/completions','gemini-b')]
            free_primary=failure in {'unsent_primary','stored_tool_queue','cooled_primary'}
            if not free_primary:expected.insert(0,('https://primary.invalid/v1/chat/completions','gemini-a'))
            test.assertEqual(expected,sent)
            test.assertEqual(len(expected),ledger.cost()['admitted_requests'],'Every physical supplier attempt owns a separate admission')
            requests=journal.read()['requests'];old_id=next(iter(requests));old=requests[old_id]
            if free_primary or failure in {'primary_returns','peer_failed_in_queue'}:
                test.assertEqual(1,len(requests))
                if failure in {'primary_returns','peer_failed_in_queue'}:
                    test.assertEqual(['vision_primary','vision_secondary','vision_primary'],checked)
            elif failure!='timeout':
                replacement=requests[old['resolution']['consumed_by']]
                test.assertEqual([old_id],replacement['replaces'])
                test.assertEqual('rejected',old['resolution']['original_outcome'])
            test.assertEqual(len(expected),registered_calls(journal.read(),'plan'),'Only proven unsent work releases its reservation')
            ledger.complete(worker,state='diagnosed')

    with TemporaryDirectory() as tmp:
        job=Path(tmp);journal=PlanningJournal(job/'journal.json',child='B1',scope_key='scope')
        trace=job/'old';trace.mkdir()
        identity=journal.reserve('plan',context={'roles':['func'],'trace':'old'})
        journal.physical(identity,1);journal.settle(identity)
        grant=journal.resolve_request(identity,reason='User authorized bounded recovery')
        test.assertNotIn('expires_at',grant['resolution'],'A queued replacement must not expire while budget waits')
        from core.vision_errors import VisionRequestError
        with patch.object(vision,'gemini_clients',return_value=[secondary]), \
                patch('core.model_call_health.model_provider_cooldown_active',return_value=True):
            with test.assertRaises(VisionRequestError) as cooling:
                journal.execute_request('plan',job=job,trace=job/'next',context={'roles':['func']},
                    invoke=lambda *a: test.fail('Cooling routes must not submit'))
        test.assertEqual('provider_cooldown',cooling.exception.failure_kind)
        test.assertEqual('retry_authorized',journal.read()['requests'][identity]['status'],'Cooldown cannot consume or cancel an unused recovery grant')
        journal.resolve_request(identity,reason='Close without resending',replacement=False)
        closed=journal.read()['requests'][identity]['resolution']
        raw=trace/'response.txt';raw.write_text('late original result',encoding='utf-8')
        write_json(trace/'attempts.json',[{'status':'success','transport':{'http_status':200,'response_complete':True},
            'raw_response_path':raw.name,'response_body_sha256':hashlib.sha256(raw.read_bytes()).hexdigest()}])
        journal.reconcile_requests(job)
        final=journal.read()
        test.assertEqual('received',final['requests'][identity]['status'])
        test.assertEqual(closed,final['requests'][identity]['resolution_history'][-1])
        test.assertEqual(1,registered_calls(final,'plan'),'Late original receipt recovery sends no replacement')
def verify_transport_checkpoint(test):
    import csv
    import httpx
    from core.planning_journal import PlanningJournal,PlanningJournalError,PlanningResponsePending
    from core.io import read_json
    from core import vision_gemini_client as vision
    from core.planning_lookup import read_stored_response
    official=dict(model='fixture-sol',api_key='fixture')
    key='local-original';response_id='resp_original'
    for status in ('completed','failed','in_progress'):
        body={'id':response_id,'object':'response','status':status,'model':official['model'],
              'metadata':{'factory_planning_request':key},'output':[{'type':'message','content':[{'type':'output_text','text':'{}'}]}]}
        with patch('core.planning_lookup._read',return_value=(body,json.dumps(body).encode())) as lookup:
            saved=read_stored_response(official,'https://fixture.invalid/v1/responses',response_id,key)
            test.assertEqual('https://fixture.invalid/v1/responses/'+response_id,lookup.call_args.args[1])
            if status=='in_progress':test.assertIsNone(saved)
            else:test.assertEqual('received' if status=='completed' else 'rejected',PlanningJournal._received_status(200,saved[1]))

    client=dict(name='existing',model='fixture-sol',protocol='openai',base_url='https://fixture.invalid/v1',
                api_key='fixture',key_env='FIXTURE_API_KEY')
    route=dict(provider='existing',model='fixture-sol',local_request_id=key,endpoint_path='/v1/chat/completions')
    def event(packet):
        return ('data: '+json.dumps(packet)+'\n\n').encode()
    text='{"copy":"One Touch"}'
    fragments=(text[:13],text[13:])
    chat=b''.join(event({'choices':[{'index':0,'delta':{'content':s}}]}) for s in fragments)
    restored=vision.saved_vision_attempt(chat+b'data: [DONE]\n\n',dict(route,protocol='openai'))
    test.assertEqual(('success',text),(restored['status'],restored['response_text']))
    delta=b''.join(event({'type':'response.output_text.delta','delta':s}) for s in fragments)
    for terminal in ('completed','failed','incomplete'):
        stream=delta+event({'type':'response.'+terminal,'response':{'status':terminal}})
        restored=vision.saved_vision_attempt(stream,dict(route,protocol='openai_responses',endpoint_path='/v1/responses'))
        test.assertEqual(terminal=='completed',restored['status']=='success')
    real_client=httpx.AsyncClient
    for lost in (False,True):
        with TemporaryDirectory() as tmp:
            job=Path(tmp);trace=job/'work';journal=PlanningJournal(job/'journal.json',child='B1',scope_key='scope')
            posts=[]
            def remote(request):
                posts.append(request.headers['X-Client-Request-Id'])
                if lost:raise TimeoutError('Supplier completed; local connection received no headers')
                return httpx.Response(200,headers={'x-request-id':'provider-exact'},json={'choices':[{'message':{'content':'{}'}}]})
            def invoke(identity,dispatch,provider):
                (dispatch/'request.txt').write_text('same source prompt',encoding='utf-8')
                vision._post_vision_request(client,client['base_url']+'/chat/completions',lambda:{'model':client['model']},
                    headers={},timeout_seconds=2,deadline=None,on_submit=lambda:journal.physical(identity,1))
                raise KeyboardInterrupt('Simulate interruption after body commit and before parsing')
            with (
                patch.object(vision,'gemini_clients',return_value=[client]),
                patch.object(vision,'provider_run_circuit_open',return_value=False),
                patch.object(vision,'provider_concurrency_slot'),
                patch('core.batch_ledger.admit_paid_request',return_value='fixture-admission'),
                patch.object(vision.httpx,'AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(remote),**kw)),
            ):
                with test.assertRaises(PlanningResponsePending if lost else KeyboardInterrupt):
                    journal.execute_request('plan',job=job,trace=trace,context={'roles':['size']},invoke=invoke)
            identity,row=next(iter(journal.read()['requests'].items()))
            test.assertEqual('unknown' if lost else 'submitted',row['status'])
            if lost:
                import shutil
                completion=job/'completion';completion.mkdir()
                shutil.copytree(trace,completion/'work');shutil.copy2(journal.path,completion/'journal.json')
                export=job/'provider.csv'
                record={'Request ID':'remote-failure','上游请求 ID':'upstream-failure','模型':client['model'],
                        '日志类型':'错误','额度':'0.000','输入 Tokens':'0','输出 Tokens':'0'}
                detail={'request_path':'/v1/chat/completions','status_code':502,
                        'error_code':'upstream_unavailable','provider_owned_failure':True}
                def write_export(details):
                    with export.open('w',encoding='utf-8',newline='') as handle:
                        row={**record,'详情':json.dumps(details)}
                        writer=csv.DictWriter(handle,fieldnames=list(row));writer.writeheader();writer.writerow(row)
                write_export(detail)
                test.assertIsNone(journal.import_provider_export(job,identity,export))
                test.assertEqual('unknown',journal.read()['requests'][identity]['status'])
                # A legacy POST without response headers can match only one wire digest, model, route and ingress window.
                from core.io import write_json
                from core.planning_journal import journal_path
                legacy=job/'legacy';(legacy/'work').mkdir(parents=True)
                legacy_path=journal_path(legacy,'B1');legacy_path.parent.mkdir(parents=True)
                old=journal.read();old['requests'][identity].pop('submission')
                old['requests'][identity]['context'].pop('durable_send');write_json(legacy_path,old)
                digest=hashlib.sha256(b'exact original POST').hexdigest()
                write_json(legacy/'work/attempts.json',[{'model':client['model'],'elapsed_ms':250,
                    'transport':{'endpoint_path':detail['request_path'],'request_body_sent_ms':1,'request_body_sha256':digest}}])
                original=PlanningJournal(legacy_path,child='B1',scope_key='scope',initialize=False)
                write_export({**detail,'request_body_sha256':digest,'request_received_at':row['created_at']})
                collision=journal_path(legacy,'B2');collision.parent.mkdir(parents=True)
                sibling=journal.read();sibling['child']='B2';write_json(collision,sibling)
                test.assertIsNone(original.import_provider_export(legacy,identity,export))
                sibling['requests'][identity]['physical_count']=0;write_json(collision,sibling)
                test.assertEqual('failed',original.import_provider_export(legacy,identity,export)['outcome'])
                write_export({**detail,'client_request_id':posts[0]})
                test.assertEqual('failed',journal.import_provider_export(job,identity,export)['outcome'])
                snapshot=journal.read()
                journal.import_provider_export(job,identity,export)
                test.assertEqual(snapshot,journal.read())
                test.assertEqual('rejected',snapshot['requests'][identity]['status'])
                alternate={**client,'name':'reserve','base_url':'https://reserve.invalid/v1'}
                alias={**client,'name':'alias-for-original'}
                with patch.object(vision,'gemini_clients',return_value=[client,alias,alternate]),patch.object(vision,'ordered_gemini_clients',return_value=[client,alias,alternate]), \
                     patch('core.model_call_health.model_provider_cooldown_active',return_value=False):
                    retried,_,_=journal.execute_request('plan',job=job,trace=job/'retry',context={'roles':['size']},
                        invoke=lambda k,*_:journal.physical(k,1))
                test.assertEqual([identity],journal.read()['requests'][retried]['replaces'])
                test.assertEqual('reserve',journal.read()['requests'][retried]['context']['provider'])
                test.assertEqual(retried,journal.read()['requests'][identity]['resolution']['consumed_by'])
                other=PlanningJournal(completion/'journal.json',child='B1',scope_key='scope',initialize=False)
                wire=json.dumps({'choices':[{'message':{'content':'{}'},'finish_reason':'stop'}]}).encode()
                body=completion/'original.http';body.write_bytes(wire)
                record.update({'日志类型':'消费','额度':'0.001','输出 Tokens':'3'})
                write_export({'request_path':detail['request_path'],'status_code':200,'client_request_id':posts[0],
                              'response_body_sha256':hashlib.sha256(wire).hexdigest()})
                other.import_provider_export(completion,identity,export)
                with test.assertRaises(PlanningResponsePending):other.resolve_request(identity,reason='Already charged; recover original')
                body.write_bytes(b'wrong')
                with test.assertRaises(PlanningJournalError):other.import_provider_export(completion,identity,export,response_body=body)
                body.write_bytes(wire)
                for _ in range(2):other.import_provider_export(completion,identity,export,response_body=body)
                recovered=other.read()['requests'][identity]
                test.assertEqual('received',recovered['status']);test.assertEqual('0.001',recovered['provider_result']['charge'])
                test.assertEqual(1,registered_calls(other.read(),'plan'))
                # A real supplier echo can recover an old POST with no local transport file.
                orphan=job/'orphan';(orphan/'work').mkdir(parents=True)
                shutil.copy2(trace/'request.txt',orphan/'work/request.txt')
                write_json(orphan/'journal.json',old)
                orphan_book=PlanningJournal(orphan/'journal.json',child='B1',scope_key='scope',initialize=False)
                with patch.object(vision,'gemini_clients',return_value=[client]):
                    for account in ('','other-account'):
                        test.assertIsNone(orphan_book.import_provider_export(orphan,identity,export,source_provider=account))
                    record['模型']='neighbor';write_export({**detail,'client_request_id':posts[0]})
                    test.assertIsNone(orphan_book.import_provider_export(orphan,identity,export,source_provider=client['name']))
                    record['模型']=client['model']
                    write_export({'request_path':detail['request_path'],'client_request_id':posts[0],'status_code':200,
                                  'response_body_sha256':hashlib.sha256(wire).hexdigest()})
                    matched=orphan_book.import_provider_export(orphan,identity,export,source_provider=client['name'],response_body=body)
                    test.assertEqual(('completed','received'),(matched['outcome'],orphan_book.read()['requests'][identity]['status']))
            else:
                journal.reconcile_requests(job,roles=['size'])
                received=journal.read()['requests'][identity]
                test.assertEqual('received',received['status'])
                event=read_json(trace/'attempts.json')[-1]
                test.assertEqual('{}',(trace/event['response_path']).read_text(encoding='utf-8'))
                test.assertEqual('provider-exact',event['transport']['response_headers']['x-request-id'])
                receipt=job/received['result_path']
                receipt.write_bytes(receipt.read_bytes()[:-1])
                with test.assertRaises(PlanningJournalError):
                    journal.settle_attempt(identity,job=job,trace=trace)
                journal.reconcile_requests(job,roles=['size'])
                test.assertEqual([identity],journal.blocking_requests({'roles':['size']}))
                test.assertEqual([identity],journal.blocking_requests({'roles':['func']}))
            test.assertEqual(1,len(posts))
            test.assertEqual(2 if lost else 1,registered_calls(journal.read(),'plan'))
    from core.service_response import request_admission_scope, RequestNotSent
    with TemporaryDirectory() as tmp:
        job = Path(tmp);journal = PlanningJournal(job/'journal.json',child='B1',scope_key='scope')
        async def disconnected(request):
            await request.extensions['trace']('connection.connect_tcp.failed', {})
            raise httpx.ConnectError('offline connector')
        for index in range(4):
            trace = job / str(index);trace.mkdir();(trace/'request.txt').write_text('original',encoding='utf-8')
            identity = journal.reserve('plan',context={'roles':['size'], 'trace':str(index)})
            journal.physical(identity,1)
            with (patch.object(vision.httpx,'AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(disconnected),**kw)),
                  request_admission_scope(trace/'admission'), test.assertRaises(RequestNotSent)):
                vision._post_json_once(client['base_url'], {}, {},
                    checkpoint=lambda stage,evidence,body:journal.save_transport(identity,trace,stage,
                        {**evidence,'client_request_id':vision.request_key_for_planning(identity)},body))
            for _ in range(2):journal.settle_attempt(identity,job=job,trace=trace)
            test.assertEqual(0,journal.read()['requests'][identity]['count'])
        test.assertEqual(0,registered_calls(journal.read(),'plan'))
        trace=job/'funding';trace.mkdir();(trace/'request.txt').write_text('original plan',encoding='utf-8')
        key=journal.reserve('plan',context={'roles':['size'],'trace':'funding'})
        journal.physical(key,1)
        wire=b'{"error":{"code":"funding_temporarily_unavailable","message":"request id: external-503"}}'
        journal.save_transport(key,trace,'body_received',{'http_status':503,'response_complete':True,
            'response_bytes':len(wire),'client_request_id':vision.request_key_for_planning(key)},wire)
        for _ in range(2):journal.settle_attempt(key,job=job,trace=trace)
        row=journal.read()['requests'][key]
        test.assertEqual(('unknown',1,'external-503','check_funding_after_cooldown'),(row['status'],
            row['physical_count'],row['response_error']['supplier_request_id'],row['response_error']['next_action']))
        test.assertEqual([key],journal.blocking_requests({'roles':['size']}))
        job=job/'other';job.mkdir()
        journal=PlanningJournal(job/'other.json',child='B2',scope_key='other')
        trace=job/'refusal';trace.mkdir();(trace/'request.txt').write_text('original',encoding='utf-8')
        refused=journal.reserve('plan',context={'roles':['func'],'trace':'refusal'})
        journal.physical(refused,1)
        wire=b'{"error":{"code":"model_not_found"}}'
        journal.save_transport(refused,trace,'body_received',{'http_status':503,'response_complete':True,
            'response_bytes':len(wire),'client_request_id':vision.request_key_for_planning(refused)},wire)
        journal.settle_attempt(refused,job=job,trace=trace)
        arrivals=[]
        for _ in range(2):
            journal.recover_idle_requests(job,queue=arrivals.append,now=0)
            test.assertEqual([refused],[a['request_id'] for a in arrivals])
            journal.dispatched_arrival(refused,arrivals[0]['evidence'])
    verify_idle_planning_recovery(test,client)


def verify_idle_planning_recovery(test,client):
    from core.io import read_json
    import httpx
    from core import vision_gemini_client as vision
    from core.planning_lookup import lookup_binding
    from core.planning_journal import PlanningJournal,PlanningResponsePending
    client={**client,'capabilities':['stored_chat_completions']}
    true_async,true_sync=httpx.AsyncClient,httpx.Client
    for before_http in (True,False):
        with TemporaryDirectory() as tmp,ExitStack() as stack:
            job=Path(tmp);book=PlanningJournal(job/'journal.json',child='B1',scope_key='scope')
            sent=[];gets=[];arrivals=[]
            def remote(request):
                if request.method=='POST':
                    content=json.loads(request.content)
                    test.assertIs(content['store'],True)
                    sent.append(content['metadata']['factory_planning_request'])
                    raise TimeoutError('Lost connection after submission')
                gets.append(request.url.path)
                record={'id':'chatcmpl-original','model':client['model'],
                        'metadata':{'factory_planning_request':sent[0]},'choices':[{'message':{'content':'{}'}}]}
                if len(gets)==1:return httpx.Response(200,json={'data':[]})
                if len(gets)==2:return httpx.Response(200,json={'data':[{**record,'metadata':{'factory_planning_request':'neighbor'}}]})
                if request.url.path.endswith('/chat/completions'):
                    test.assertEqual(sent[0],request.url.params['metadata[factory_planning_request]'])
                    return httpx.Response(200,json={'data':[record]})
                return httpx.Response(200,json=record)
            stack.enter_context(patch.object(vision,'gemini_clients',return_value=[client]))
            stack.enter_context(patch('core.provider_smoke_store.read_smoke_results',return_value=[
                {'provider':client['name'],'scope':'visual_planning','steps':[{'stored_completion_verified':lookup_binding(client)}]}]))
            stack.enter_context(patch.object(vision,'provider_run_circuit_open',return_value=False))
            stack.enter_context(patch.object(vision,'provider_concurrency_slot'))
            stack.enter_context(patch('core.batch_ledger.admit_paid_request',return_value='fixture'))
            stack.enter_context(patch.object(httpx,'AsyncClient',side_effect=lambda **kw:true_async(transport=httpx.MockTransport(remote),**kw)))
            stack.enter_context(patch.object(httpx,'Client',side_effect=lambda **kw:true_sync(transport=httpx.MockTransport(remote),**kw)))
            if before_http:stack.enter_context(patch.object(vision,'_post_json_once',side_effect=KeyboardInterrupt))
            def invoke(key,trace,provider):
                (trace/'request.txt').write_text('original roles')
                vision._post_vision_request(client,client['base_url']+'/chat/completions',lambda:{'model':client['model']},headers={},
                    timeout_seconds=2,deadline=None,on_submit=lambda:book.physical(key,1))
            with test.assertRaises(KeyboardInterrupt if before_http else PlanningResponsePending):
                book.execute_request('plan',job=job,trace=job/'wire',context={'initial_key':'child-style'},invoke=invoke)
            key,row=next(iter(book.read()['requests'].items()))
            def restart(now):
                resumed=PlanningJournal(book.path,child='B1',scope_key='scope',initialize=False)
                resumed.recover_idle_requests(job,queue=arrivals.append,now=now)
            if not before_http:
                test.assertEqual((1,1),(len(sent),len(gets)))
                due=read_json(job/'wire/result_lookup.json')['next_at']
                for now in (due-1,due,due+1):
                    restart(now);test.assertEqual([],arrivals)
                test.assertEqual(2,len(gets))
            restart(100 if before_http else due+70)
            event,=arrivals;test.assertEqual((key,[]),(event['request_id'],event['roles']))
            book.dispatched_arrival(key,event['evidence']);restart(1000 if before_http else due+1000)
            row=book.read()['requests'][key]
            test.assertEqual(('not_sent',0) if before_http else ('received',1),(row['status'],row['physical_count']))
            test.assertEqual((0,0) if before_http else (1,4),(len(sent),len(gets)))
            test.assertEqual(1,len(arrivals))
