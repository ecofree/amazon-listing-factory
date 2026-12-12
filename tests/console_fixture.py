"""Exercise console HTTP handlers with synthetic orders and in-memory request bytes."""
from pathlib import Path
from tempfile import TemporaryDirectory
from io import BytesIO
from http.client import HTTPResponse
from types import SimpleNamespace
from urllib.parse import urlsplit
import re, threading, time, os
import requests
from core.batch_ledger import BatchLedger
from core.io import file_sha256,write_json
from tests.workspace_fixture import enroll_test_workspace


def console_session(server):
    """Use the real HTTP request parser, handlers, response parser and status codes."""
    class Adapter(requests.adapters.BaseAdapter):
        def send(self, request, **_):
            url = urlsplit(request.url)
            body = request.body or b''
            if isinstance(body, str):
                body = body.encode()
            headers = {'Host': url.netloc, **request.headers}
            head = '\r\n'.join([f'{request.method} {request.path_url} HTTP/1.0',
                                *(f'{k}: {v}' for k, v in headers.items()), '', ''])
            response_bytes = BytesIO()
            connection = SimpleNamespace(makefile=lambda *_: BytesIO(head.encode('ascii') + body),
                                         sendall=response_bytes.write)
            server.RequestHandlerClass(connection, ('127.0.0.1', 0), server)
            raw = HTTPResponse(SimpleNamespace(makefile=lambda *_: BytesIO(response_bytes.getvalue())))
            raw.begin()
            result = requests.Response()
            result.status_code = raw.status
            result.headers.update(raw.headers)
            result._content = raw.read()
            return result

        def close(self):
            pass

    client = requests.Session()
    client.trust_env = False
    client.mount(f'http://127.0.0.1:{server.server_port}/', Adapter())
    return client


def verify_revision_handoff(test):
    import subprocess,sys
    from time import monotonic,sleep
    with TemporaryDirectory() as temp:
        root=Path(temp);ledger=BatchLedger(root/'original.sqlite')
        ledger.create(policy={},source_revision='old')
        marker=root/'revision';marker.write_text('old');exits=root/'stop'
        script="""
from pathlib import Path
from sys import argv
from os import getpid
from threading import Event,Thread
from time import sleep
from core import batch_ledger as bl,production_batch as pb
root=Path(argv[1]);bl.workspace_ledger_path=lambda:root/'original.sqlite'
(root/'resident.pid').write_text(str(getpid()))
pb.production_revision=lambda:(root/'revision').read_text()
stop=Event()
def watch():
 while not (root/'stop').exists():sleep(.025)
 stop.set()
Thread(target=watch,daemon=True).start()
result=pb.run_batch(bl.workspace_ledger_path(),poll_seconds=.05,stop_event=stop)
print('retired' if result['retired'] else 'stopped',flush=True)
"""
        def launch():return subprocess.Popen([sys.executable,'-B','-c',script,str(root)],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        def wait_for(condition):
            end=monotonic()+8
            while monotonic()<end:
                if condition():return
                sleep(.04)
            test.fail('Dispatcher handoff deadline expired')
        old=launch()
        try:
            def registered():
                identity=ledger.settings()['dispatcher'] or ''
                pidfile=root/'resident.pid'
                return pidfile.exists() and identity.partition(':')[0]==pidfile.read_text() and bool(identity)
            wait_for(registered)
            marker.write_text('new')
            wait_for(lambda:ledger.settings()['paused'])
            ledger.rebind_source(expected='old',revision='new',decision_id='activate-new',reason='Verified revision')
            ledger.pause(False)
            test.assertEqual('retired',old.communicate(timeout=8)[0].strip())
        finally:
            if old.poll() is None:exits.touch();old.wait(timeout=8)
        (root/'resident.pid').unlink()
        new=launch()
        try:
            wait_for(registered)
            first=ledger.settings()['heartbeat']
            wait_for(lambda:ledger.settings()['heartbeat']>first)
            test.assertFalse(ledger.settings()['paused'])
        finally:exits.touch()
        test.assertEqual('stopped',new.communicate(timeout=8)[0].strip())
        test.assertFalse(ledger.settings()['paused'])


def verify_dispatcher_health(test):
    from unittest.mock import patch
    from core import production_batch
    from core.batch_console import make_server

    with TemporaryDirectory() as temp:
        ledger = BatchLedger(Path(temp) / 'ledger.sqlite')
        revision = 'offline-health'
        ledger.create(policy={}, source_revision=revision)
        with patch('core.batch_ledger.workspace_ledger_path', return_value=ledger.path), \
             patch.object(production_batch, 'production_revision', return_value=revision), \
             patch.dict(os.environ, FACTORY_ALERT_CHANNEL='webhook', FACTORY_ALERT_WEBHOOK_URL='https://fixture.invalid/never-called'):
            for paused in (True, False):
                ledger.pause(paused)
                server = make_server(ledger.path, port=0)
                stop = threading.Event()
                worker = threading.Thread(target=production_batch.run_batch, args=(ledger.path,),
                                          kwargs={'stop_event': stop, 'poll_seconds': .02})
                server.dispatch_required = True
                server.dispatcher_thread = worker
                worker.start()
                try:
                    with console_session(server) as client:
                        deadline = time.monotonic() + 3
                        while True:
                            response = client.get(f'http://127.0.0.1:{server.server_port}/healthz')
                            if response.status_code == 200 or time.monotonic() >= deadline:
                                break
                            time.sleep(.02)
                        test.assertEqual(200, response.status_code, response.text)
                        test.assertEqual(paused, response.json()['paused'])
                finally:
                    stop.set()
                    worker.join(3)
                    server.server_close()
                test.assertFalse(worker.is_alive())
                test.assertEqual(paused, bool(ledger.settings()['paused']))
                test.assertEqual(0, ledger.cost()['admitted_requests'])


def verify_console_contract(test):
    from core.batch_console import make_server
    from core.production_batch import review_revision
    from core.job import create_job,load_job
    from core.plugin import load_plugin
    with TemporaryDirectory() as tmp:
        root=Path(tmp);ledger=BatchLedger(root/'workspace.sqlite')
        ledger.create(policy={'workers':1,'max_attempts':1},source_revision='synthetic')
        enroll_test_workspace(test,ledger)
        spec={'seller_id':'test-seller','seed_asin':'B000000001','category':'artificial_tree','brand':'safeplus','sku_prefix':'T'}
        job=create_job(plugin=load_plugin('artificial_tree'),seed_asin=spec['seed_asin'],brand='safeplus',sku_prefix='T',seller_id='test-seller',gtin_exempt=True,out_root=root/'orders')
        row=ledger.enqueue(spec,job,group='one')
        test.assertEqual(row['id'],ledger.enqueue(spec,root/'would-be-duplicate',group='two')['id'])
        with test.assertRaises(ValueError):ledger.enqueue({**spec,'config_sha256':'changed'},root/'duplicate')
        ledger.initialized(row['id']);worker=ledger.claim(ttl=30)
        ledger.complete(worker,state='exception',reason='Missing explicit business evidence',review_revision=review_revision(job))
        server=make_server(ledger.path,port=0)
        origin=f'http://127.0.0.1:{server.server_port}';client=console_session(server)
        try:
            page=client.get(origin,timeout=3);test.assertEqual(200,page.status_code)
            health=client.get(origin+'/healthz',timeout=3)
            test.assertEqual(503,health.status_code)
            test.assertIn('notification_loop_stopped',health.json()['reasons'])
            server.dispatch_required=True
            health=client.get(origin+'/healthz',timeout=3)
            test.assertIn('dispatcher_stalled',health.json()['reasons'])
            token=re.search("const token='([^']+)'",page.text)[1]
            headers={'Origin':origin,'X-Factory-Token':token}
            test.assertEqual(409,client.post(origin+'/api/action',json={},timeout=3).status_code)
            view=client.get(origin+'/api/evidence/'+row['id'],timeout=3).json()
            body={'id':row['id'],'action':'business_input','decision_id':'business-one','reason':'Synthetic evidence only',
                'expected_snapshot':view['snapshot'],'data':{'schema':'business-input-v2','scope':{
                    'brand':'safeplus','marketplace':'US','category_id':'artificial_tree'},
                    'source':'Synthetic source','values':{'contains_battery':False}}}
            first=client.post(origin+'/api/action',json=body,headers=headers,timeout=3)
            test.assertEqual(200,first.status_code,first.text)
            after=file_sha256(job/'job.json')
            replay=client.post(origin+'/api/action',json=body,headers=headers,timeout=3)
            test.assertEqual(first.json(),replay.json())
            test.assertEqual(after,file_sha256(job/'job.json'))
            test.assertIs(False,load_job(job)['contains_battery'])
            test.assertEqual('queued',ledger.rows()[0]['state'])
            stale={**body,'decision_id':'new-id','reason':'Stale view'}
            test.assertEqual(409,client.post(origin+'/api/action',json=stale,headers=headers,timeout=3).status_code)
            status=client.get(origin+'/api/status',timeout=3).json()
            test.assertFalse(status['dispatcher_alive']);test.assertEqual(0,status['cost']['admitted_requests'])
            # Arbitrary paths/retired receipt schemes and unacknowledged risk never reach an owner.
            current=client.get(origin+'/api/evidence/'+row['id'],timeout=3).json()
            invalid={'id':row['id'],'action':'resolve_service','decision_id':'unsafe','reason':'Not authorized',
                'expected_snapshot':current['snapshot'],'receipt':'../outside.json','receipt_sha256':'0'*64,'resolution':'approve_one_retry'}
            test.assertEqual(409,client.post(origin+'/api/action',json=invalid,headers=headers,timeout=3).status_code)
            test.assertEqual(0,ledger.cost()['admitted_requests'])
        finally:client.close();server.server_close()
